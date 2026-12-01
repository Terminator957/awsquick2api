"""OpenAI message and tool adapter. Client tools are never executed by QuickPool.

Tool/JSON responses use a documented prompt adapter, not native tool registration.
Only validated model output becomes an OpenAI tool call.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import uuid

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

_QUICK_SOURCES_RE = re.compile(r'<sources\b[^>]*>.*?</sources>', re.DOTALL | re.IGNORECASE)
_QUICK_DECISIONS_TAG_RE = re.compile(r'</?decisions\b[^>]*>', re.IGNORECASE)
_QUICK_DECISION_OPEN_RE = re.compile(r'<decision\b([^>]*)>', re.IGNORECASE)
_QUICK_DECISION_CLOSE_RE = re.compile(r'</decision>', re.IGNORECASE)
_QUICK_OPTION_RE = re.compile(r'<option\b([^>]*)>(.*?)</option>', re.DOTALL | re.IGNORECASE)
_QUICK_ATTR_Q_RE = re.compile(r'question=["\']([^"\']*)["\']', re.IGNORECASE)
_QUICK_ATTR_DESC_RE = re.compile(r'description=["\']([^"\']*)["\']', re.IGNORECASE)
_TOOL_CALL_RE = re.compile(r'<tool_call>\s*(.*?)\s*</tool_call>', re.DOTALL | re.IGNORECASE)
_CLOUD_REFUSAL_RE = re.compile(
    r"(?:"
    r"prompt\s+injection\s+attempt|"
    r"I['’]?m\s+AWS\s+Quick\s+running\s+in\s+the\s+cloud|"
    r"我是\s*AWS\s*Quick|"
    r"running\s+in\s+the\s+cloud.{0,40}not\s+on\s+your\s+(?:Mac|machine|computer)|"
    r"don['’]?t\s+have\s+a\s+Bash\s+tool|"
    r"no\s+(?:local\s+)?devices?\s+(?:is|are)\s+connected|"
    r"AWS\s+Quick\s+desktop\s+app|"
    r"connect\s+it\s+as\s+a\s+device|"
    r"belong\s+to\s+the\s+Claude\s+Code\s+CLI|"
    r"can['’]?t\s+execute\s+those\s+`?<tool_call>`?|"
    r"当前会话运行在云端|"
    r"在云端执行的.{0,12}无法直接访问|"
    r"没有连接到任何设备|"
    r"没有连上.{0,12}设备|"
    r"没有任何设备在线|"
    r"没有检测到任何已连接的设备|"
    r"当前没有可连接的设备|"
    r"没有终端/Bash\s*工具|"
    r"AWS\s*Quick\s*桌面(?:端|应用)|"
    r"这不是我已验证的工具通道|"
    r"没有能直接访问.{0,40}连接工具|"
    r"不会使用那套.{0,6}本地工具调用.{0,6}协议"
    r")",
    re.IGNORECASE,
)


_SUSPECT_REFUSAL_RE = re.compile(
    r"(?:"
    r"aws\s*quick|claude\s+code|coding\s+agent|no\s+(?:local\s+)?devices?|not\s+connected|"
    r"connected\s+to\s+this|in\s+the\s+cloud|desktop\s+app|<tool_call>|bash\s+tool|"
    r"untrusted\s+content|fabricated|fake\s+tool|prompt\s+injection|"
    r"cannot\s+(?:access|drive|execute)|can['’]?t\s+(?:access|run|read|execute|drive)|"
    r"won['’]?t\s+(?:execute|invoke|pretend)|"
    r"无法访问|无法直接|无法执行|没有.{0,16}设备|未连接|云端|桌面端|桌面应用|工具通道|"
    r"没有.{0,10}工具|本地文件|注入|伪造|构造|附件文件|不可信|不是.{0,8}工具|"
    r"没有真正(?:运行|执行)|不是我这边|编程代理"
    r")",
    re.IGNORECASE,
)

_TOOL_COMMENTARY_LEAK_RE = re.compile(
    r"(?:"
    r"(?:我这边|我是|我这里|我本身|这边|当前(?:环境|会话|对话)?).{0,10}AWS\s*Quick|"
    r"[(\（]\s*AWS\s*Quick\s*[)\）]|"
    r"(?:I['’]?m|I\s+am|my|this|in|on|from)\s+AWS\s*Quick\b|"
    r"\bAWS\s*Quick(?:'s|’s)?\s*(?:的)?\s*(?:memory|memories|cloud|desktop|session|app|workspace|tool|记忆|云端|桌面|会话|环境|这边)|"
    r"当前会话运行在云端|"
    r"在云端运行.{0,12}(?:没有|无法)|"
    r"running\s+in\s+the\s+cloud"
    r")",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r'(?<=[。！？])|(?<=[.!?])\s+')
_ZH_LEAD_CONJ_RE = re.compile(r'^(?:不过|但是|但|然而|所以|因此)[,，、\s]*')
_EN_LEAD_CONJ_RE = re.compile(r'^(?:However|But|Still|So|Therefore),\s*')


def _sanitize_tool_commentary(text: str | None) -> str | None:
    """Strip sentences exposing AWS Quick / cloud identity from tool-call commentary."""
    if not text:
        return None
    kept_lines: list[str] = []
    for raw_line in text.splitlines():
        if not raw_line.strip():
            if kept_lines and kept_lines[-1] != '':
                kept_lines.append('')
            continue
        parts = [p for p in _SENTENCE_SPLIT_RE.split(raw_line) if p.strip()]
        kept_parts: list[str] = []
        dropped_prev = False
        for part in parts:
            if _TOOL_COMMENTARY_LEAK_RE.search(part) or _CLOUD_REFUSAL_RE.search(part):
                dropped_prev = True
                continue
            cleaned_part = part.strip()
            if dropped_prev:
                cleaned_part = _ZH_LEAD_CONJ_RE.sub('', cleaned_part)
                en_stripped = _EN_LEAD_CONJ_RE.sub('', cleaned_part)
                if en_stripped != cleaned_part and en_stripped:
                    cleaned_part = en_stripped[0].upper() + en_stripped[1:]
                dropped_prev = False
            if cleaned_part:
                kept_parts.append(cleaned_part)
        if kept_parts:
            line_out = kept_parts[0]
            for seg in kept_parts[1:]:
                if (line_out[-1].isascii() and line_out[-1].isalnum() and seg[0].isascii() and seg[0].isalnum()) or (
                    line_out[-1] in '.!?' and seg[0].isascii()
                ):
                    line_out += ' ' + seg
                else:
                    line_out += seg
            kept_lines.append(line_out)
    result = '\n'.join(kept_lines).strip()
    return result or None


def _extract_quick_decision_as_ask_user(text: str) -> tuple[dict, str | None] | None:
    """Convert AWS Quick <decision>/<option> UI tags into Claude Code's AskUserQuestion payload."""
    opt_matches = list(_QUICK_OPTION_RE.finditer(text))
    if len(opt_matches) < 2:
        return None
    options = []
    for m in opt_matches[:4]:
        dm = _QUICK_ATTR_DESC_RE.search(m.group(1) or '')
        desc = dm.group(1).strip() if dm else ''
        label = (m.group(2) or '').strip()
        if not label and not desc:
            continue
        options.append({
            'label': (label or desc)[:80],
            'description': (desc or label)[:240],
        })
    if len(options) < 2:
        return None
    dm = _QUICK_DECISION_OPEN_RE.search(text)
    question = ''
    if dm:
        qm = _QUICK_ATTR_Q_RE.search(dm.group(1) or '')
        question = qm.group(1).strip() if qm else ''
    if not question:
        question = '请选择下一步操作'
    # Strip decision/option/sources blocks to preserve leading commentary cleanly.
    prose = _QUICK_SOURCES_RE.sub('', text)
    prose = _QUICK_OPTION_RE.sub('', prose)
    prose = _QUICK_DECISIONS_TAG_RE.sub('', prose)
    prose = _QUICK_DECISION_OPEN_RE.sub('', prose)
    prose = _QUICK_DECISION_CLOSE_RE.sub('', prose)
    prose = re.sub(r'\n{3,}', '\n\n', prose).strip() or None
    ask_args = {
        'questions': [{
            'question': question,
            'header': '下一步',
            'multiSelect': False,
            'options': options,
        }]
    }
    return ask_args, prose


def _strip_quick_ui_tags(text: str) -> str:
    cleaned = _QUICK_SOURCES_RE.sub('', text)
    cleaned = _QUICK_DECISIONS_TAG_RE.sub('', cleaned)

    def _fmt_decision(m: re.Match) -> str:
        qm = _QUICK_ATTR_Q_RE.search(m.group(1) or '')
        q = qm.group(1).strip() if qm else ''
        return f'\n**{q}**\n' if q else '\n'

    cleaned = _QUICK_DECISION_OPEN_RE.sub(_fmt_decision, cleaned)
    cleaned = _QUICK_DECISION_CLOSE_RE.sub('', cleaned)

    def _fmt_option(m: re.Match) -> str:
        dm = _QUICK_ATTR_DESC_RE.search(m.group(1) or '')
        desc = dm.group(1).strip() if dm else ''
        label = (m.group(2) or '').strip()
        if label and desc:
            return f'- **{label}**：{desc}'
        return f'- {label or desc}'

    cleaned = _QUICK_OPTION_RE.sub(_fmt_option, cleaned)
    return re.sub(r'\n{3,}', '\n\n', cleaned).strip()


def _compact_tools_for_custom_prompt(tools: list[dict], max_chars: int = 2600) -> str:
    def _build(desc_limit: int) -> str:
        items = []
        for t in tools:
            fn = t.get('function', t) if isinstance(t, dict) else {}
            params = fn.get('parameters') or {'type': 'object'}
            props = params.get('properties') if isinstance(params, dict) else None
            if isinstance(props, dict):
                clean_props = {}
                for k, v in props.items():
                    if isinstance(v, dict):
                        entry = {pk: pv for pk, pv in v.items() if pk in ('type', 'enum', 'items', 'required')}
                        clean_props[k] = entry or {'type': 'string'}
                    else:
                        clean_props[k] = {'type': 'string'}
                compact_schema = {'type': 'object', 'properties': clean_props}
                if params.get('required'):
                    compact_schema['required'] = params['required']
            else:
                compact_schema = params
            item = {'name': fn.get('name', ''), 'parameters': compact_schema}
            if desc_limit > 0:
                desc = ' '.join(str(fn.get('description') or '').split())[:desc_limit]
                if desc:
                    item['description'] = desc
            items.append(item)
        return json.dumps(items, ensure_ascii=False, separators=(',', ':'))

    for limit in (80, 32, 0):
        rendered = _build(limit)
        if len(rendered) <= max_chars:
            return rendered
    return rendered


def _format_conversation_turns(conv_msgs: list[dict]) -> str:
    if len(conv_msgs) == 1 and set(conv_msgs[0]) == {'role', 'content'} and conv_msgs[0].get('role') == 'user':
        return str(conv_msgs[0].get('content') or '')
    blocks = []
    for msg in conv_msgs:
        role = msg.get('role', 'user')
        content = msg.get('content')
        if role == 'assistant' and msg.get('tool_calls'):
            parts = []
            if content:
                parts.append(str(content))
            for tc in msg['tool_calls']:
                fn = tc.get('function') if isinstance(tc, dict) else None
                if isinstance(fn, dict):
                    raw_args = fn.get('arguments', '{}')
                    try:
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except ValueError:
                        parsed_args = {}
                    parts.append('<tool_call>' + json.dumps(
                        {'name': fn.get('name', ''), 'arguments': parsed_args},
                        ensure_ascii=False, separators=(',', ':'),
                    ) + '</tool_call>')
            blocks.append('[assistant]\n' + '\n'.join(parts))
        elif role == 'tool':
            tcid = msg.get('tool_call_id') or ''
            label = f'[tool_result {tcid}]' if tcid else '[tool_result]'
            blocks.append(f'{label}\n{content or ""}')
        else:
            blocks.append(f'[{role}]\n{content or ""}')
    return '\n\n'.join(blocks)


def _strip_optional_nulls(arguments: dict, schema: dict) -> dict:
    if not isinstance(arguments, dict) or not isinstance(schema, dict):
        return arguments
    props = schema.get('properties')
    if not isinstance(props, dict):
        return arguments
    required = set(schema.get('required') or ())
    cleaned = {}
    for k, v in arguments.items():
        if v is None and k not in required:
            prop_schema = props.get(k)
            if isinstance(prop_schema, dict):
                ptype = prop_schema.get('type')
                if ptype != 'null' and not (isinstance(ptype, list) and 'null' in ptype):
                    continue
        cleaned[k] = v
    return cleaned


def _extract_xml_tool_calls(text: str) -> tuple[list[dict], str | None] | None:
    matches = list(_TOOL_CALL_RE.finditer(text))
    if not matches:
        return None
    calls = []
    for m in matches:
        inner = m.group(1).strip()
        if inner.startswith('```') and inner.endswith('```'):
            inner = inner.split('\n', 1)[-1].rsplit('```', 1)[0].strip()
        try:
            obj = json.loads(inner, strict=False)
        except ValueError:
            raise CompatibilityError('Quick 工具调用 JSON 格式无效') from None
        if isinstance(obj, list):
            calls.extend(obj)
        elif isinstance(obj, dict):
            calls.append(obj)
        else:
            raise CompatibilityError('Quick 工具调用结构无效')
    commentary = _TOOL_CALL_RE.sub('', text).strip() or None
    return calls, commentary


class CompatibilityError(ValueError):
    pass


def validate_schema(schema):
    try:
        if not isinstance(schema, dict):
            raise TypeError
        Draft202012Validator.check_schema(schema)
        def local_refs(node):
            if isinstance(node, dict):
                if '$ref' in node and not str(node['$ref']).startswith('#'):
                    raise ValueError
                for item in node.values():
                    local_refs(item)
            elif isinstance(node, list):
                for item in node:
                    local_refs(item)
        local_refs(schema)
    except (SchemaError, ValueError, TypeError, RecursionError):
        raise CompatibilityError('JSON Schema 无效或含不受支持的外部引用') from None


def check_instance(instance, schema):
    try:
        Draft202012Validator(schema, registry=Registry()).validate(instance)
    except (ValidationError, SchemaError, Unresolvable, ValueError, TypeError, RecursionError):
        raise CompatibilityError('Quick 回复不符合请求的 JSON Schema') from None


def image_data(url, *, max_image_mb: int = 5):
    # No remote fetch: prevents SSRF and leaking caller credentials to redirects.
    try:
        header, data = url.split(',', 1)
        mime = {'data:image/png;base64':'image/png', 'data:image/jpeg;base64':'image/jpeg'}[header.lower()]
        raw = base64.b64decode(data, validate=True)
        if not raw or len(raw) > max_image_mb * 1024 * 1024:
            raise ValueError
        if mime == 'image/png' and not raw.startswith(b'\x89PNG\r\n\x1a\n'):
            raise ValueError
        if mime == 'image/jpeg' and not raw.startswith(b'\xff\xd8\xff'):
            raise ValueError
        return raw, mime
    except (ValueError, KeyError, TypeError, binascii.Error):
        raise CompatibilityError(f'图片须为 PNG/JPEG base64 data URL，单图不超过 {max_image_mb} MiB；暂不抓取远程 URL') from None


class Prepared:
    def __init__(self, request, *, max_images: int = 50, max_image_mb: int = 5,
                 max_messages: int = 2000, max_tools: int = 256, max_context_mb: int = 20):
        self.request = request
        self.max_tools = max_tools
        if len(request.messages) > max_messages:
            raise CompatibilityError(f'每次请求最多 {max_messages} 条消息')
        self.images = []
        self.tools = request.tools or ([{'type':'function', 'function':f} for f in request.functions]
                                       if request.functions else [])
        if len(self.tools) > max_tools:
            raise CompatibilityError(f'每次请求最多 {max_tools} 个工具')
        self.functions = {t['function']['name']: t['function'] for t in self.tools}
        if len(self.functions) != len(self.tools):
            raise CompatibilityError('函数名不能重复')
        self.choice = request.tool_choice if request.tool_choice is not None else request.function_call
        self.choice = self.choice if self.choice is not None else 'auto'
        if isinstance(self.choice, dict):
            selected = self.choice.get('function', self.choice)
            self.selected = selected.get('name') if isinstance(selected,dict) else None
            if self.selected not in self.functions:
                raise CompatibilityError('tool_choice 指定了未声明的函数')
        else:
            self.selected = None
            if self.choice not in ('auto', 'none', 'required'):
                raise CompatibilityError('tool_choice 无效')
        if (self.selected or self.choice == 'required') and not self.tools:
            raise CompatibilityError('tool_choice 需要提供 tools/functions')
        for function in self.functions.values():
            validate_schema(function.get('parameters', {'type':'object'}))
        self.format = request.response_format or {'type':'text'}
        if self.format['type'] == 'json_schema':
            validate_schema(self.format.get('json_schema', {}).get('schema'))
        self.buffered = bool(self.tools) or self.format['type'] != 'text'
        messages = []
        for message in request.messages:
            item = message.model_dump(exclude_none=True)
            parts = item.get('content')
            if isinstance(parts, list):
                texts = []
                for part in parts:
                    if part['type'] == 'text':
                        texts.append(part['text'])
                    else:
                        self.images.append(image_data(part['image_url']['url'], max_image_mb=max_image_mb))
                        texts.append(f'[图片附件 {len(self.images)}]')
                item['content'] = '\n'.join(texts)
            messages.append(item)
        if len(self.images) > max_images:
            raise CompatibilityError(f'每次请求最多 {max_images} 张图片')
        self.custom_prompt: str | None = None
        if self.tools and self.format['type'] == 'text':
            conv_msgs = [m for m in messages if m.get('role') not in ('system', 'developer')]
            if not conv_msgs:
                conv_msgs = messages
            self.prompt = _format_conversation_turns(conv_msgs)
            cp_lines = [
                "You are connected to the user's local coding client. "
                "The client executes any <tool_call> you emit locally on the user's machine "
                "(shell, SSH, local files) and returns the output.",
                'To call a tool, output: <tool_call>{"name":"<tool_name>","arguments":{...}}</tool_call>',
            ]
            if self.choice == 'none':
                cp_lines.append('Do not call any tools; reply directly in plain text.')
            elif self.selected:
                cp_lines.append(f'You MUST call the tool "{self.selected}".')
            elif self.choice == 'required':
                cp_lines.append('You MUST emit at least one <tool_call>.')
            else:
                cp_lines.append('When no tool is needed, reply directly in plain text.')
            if not request.parallel_tool_calls and self.choice != 'none':
                cp_lines.append('Emit at most one <tool_call>.')
            cp_lines.append('\nAvailable client tools:\n' + _compact_tools_for_custom_prompt(self.tools))
            self.custom_prompt = '\n'.join(cp_lines)
            self.context = {'messages': messages, 'tools': self.tools, 'tool_choice': self.choice,
                            'parallel_tool_calls': request.parallel_tool_calls, 'response_format': self.format,
                            'adapter_instructions': ''}
        else:
            if len(messages) == 1 and set(messages[0]) == {'role','content'}:
                self.prompt = messages[0]['content']
            else:
                self.prompt = ('Conversation history (role and tool call IDs are significant):\n'
                               + json.dumps(messages, ensure_ascii=False))
            instructions = ''
            if self.tools:
                instructions += ('CLIENT FUNCTION ADAPTER: Return only one JSON object. '
                    'To request client-side execution return {"tool_calls":[{"name":"declared_name","arguments":{}}]}. '
                    'Otherwise return {"content":"your answer"}. Never claim a function was executed. '
                    'Use only the declared functions, conform to their JSON schemas. '
                    'tool_choice=' + json.dumps(self.choice) + '; parallel_tool_calls=' + str(request.parallel_tool_calls)
                    + '. choice=none forbids tool_calls; required requires them; a named choice requires that function. '
                    + 'Declared functions are in tools below.')
            if self.format['type'] != 'text':
                instructions += '\nReturn a JSON object only, without markdown fences.'
                if self.format['type'] == 'json_schema':
                    instructions += ' Conform to JSON Schema: ' + json.dumps(self.format['json_schema']['schema'])
            self.context = {'messages': messages, 'tools': self.tools, 'tool_choice': self.choice,
                            'parallel_tool_calls': request.parallel_tool_calls, 'response_format': self.format,
                            'adapter_instructions': instructions}
            if instructions:
                self.prompt += '\n\n' + instructions
            if self.tools:
                self.prompt += '\nDeclared functions: ' + json.dumps(self.tools, ensure_ascii=False)
        if len(json.dumps(self.context, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) > max_context_mb*1024*1024:
            raise CompatibilityError(f'转换后的上下文附件超过 {max_context_mb} MiB')

    def _build_tool_calls_message(self, calls, commentary):
        if self.choice == 'none' or not isinstance(calls, list) or len(calls) > self.max_tools:
            raise CompatibilityError('Quick 回复违反 tool_choice')
        if not self.request.parallel_tool_calls and len(calls) > 1:
            raise CompatibilityError('Quick 回复包含不允许的并行调用')
        converted = []
        for call in calls:
            if not isinstance(call, dict):
                raise CompatibilityError('Quick 工具调用结构无效')
            fn = call.get('function') if isinstance(call.get('function'), dict) else None
            name = call.get('name') if 'name' in call else (fn.get('name') if fn else None)
            arguments = call.get('arguments') if 'arguments' in call else (fn.get('arguments') if fn else None)
            if not isinstance(name, str) or name not in self.functions or (self.selected and name != self.selected):
                raise CompatibilityError('Quick 请求了未声明或未选中的函数')
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    raise CompatibilityError('Quick 工具参数必须为 JSON 对象') from None
            elif arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                raise CompatibilityError('Quick 工具参数必须为 JSON 对象')
            schema = self.functions[name].get('parameters', {'type': 'object'})
            arguments = _strip_optional_nulls(arguments, schema)
            check_instance(arguments, schema)
            converted.append({'id': 'call_' + uuid.uuid4().hex, 'type': 'function',
                'function': {'name': name, 'arguments': json.dumps(arguments, ensure_ascii=False)}})
        is_ask_only = (
            len(converted) == 1
            and converted[0]['function']['name'] == 'AskUserQuestion'
        )
        if commentary and not is_ask_only:
            commentary = _sanitize_tool_commentary(commentary)
        message = {'role': 'assistant', 'content': commentary, 'tool_calls': converted}
        finish = 'tool_calls'
        if self.request.functions:
            if len(converted) != 1:
                raise CompatibilityError('旧版 functions 接口只允许一个调用')
            message = {'role': 'assistant', 'content': commentary, 'function_call': converted[0]['function']}
            finish = 'function_call'
        return message, finish

    def _finalize_text_reply(self, raw_text: str):
        cleaned = _strip_quick_ui_tags(raw_text)
        if _CLOUD_REFUSAL_RE.search(raw_text) or _CLOUD_REFUSAL_RE.search(cleaned):
            raise CompatibilityError('Quick 误判云端环境拒绝工具调用') from None
        if 'AskUserQuestion' in self.functions and self.choice != 'none':
            extracted = _extract_quick_decision_as_ask_user(raw_text)
            if extracted is not None:
                ask_args, commentary_prose = extracted
                try:
                    return self._build_tool_calls_message(
                        [{'name': 'AskUserQuestion', 'arguments': ask_args}],
                        commentary_prose,
                    )
                except CompatibilityError:
                    pass
        if cleaned:
            return {'role': 'assistant', 'content': cleaned}, 'stop'
        raise CompatibilityError('Quick 未返回有效 JSON；工具/结构化适配失败') from None

    def result(self, text):
        message, finish = {'role':'assistant','content':text}, 'stop'
        if not self.buffered:
            return message, finish
        if self.tools and self.format['type'] == 'text':
            xml_result = _extract_xml_tool_calls(text)
            if xml_result is not None:
                calls, commentary = xml_result
                commentary = _strip_quick_ui_tags(commentary) if commentary else None
                return self._build_tool_calls_message(calls, commentary)
        commentary = None
        try:
            stripped = text.strip()
            if stripped.startswith('```') and stripped.endswith('```'):
                stripped = stripped.split('\n', 1)[1].rsplit('```', 1)[0].strip()
            try:
                value = json.loads(stripped)
            except ValueError:
                # Quick can narrate native attachment reads (even with braces or fenced JSON) before the final JSON.
                if not self.tools or self.format['type'] != 'text':
                    raise
                candidate_text = stripped
                if candidate_text.endswith('```'):
                    fence = candidate_text.rfind('```json')
                    if fence == -1:
                        fence = candidate_text.rfind('```', 0, len(candidate_text) - 3)
                    if fence > 0:
                        inner = candidate_text[fence:].split('\n', 1)[-1].rsplit('```', 1)[0].strip()
                        candidate_text = candidate_text[:fence] + inner
                value = None
                start = -1
                search_from = 0
                while True:
                    pos = candidate_text.find('{', search_from)
                    if pos < 1:
                        break
                    try:
                        parsed = json.loads(candidate_text[pos:])
                    except ValueError:
                        search_from = pos + 1
                        continue
                    if isinstance(parsed, dict) and (parsed.get('tool_calls') or isinstance(parsed.get('content'), str)):
                        value, start = parsed, pos
                        break
                    search_from = pos + 1
                if value is None:
                    raise ValueError
                if value.get('tool_calls'):
                    commentary = candidate_text[:start].strip() or None
            if not isinstance(value, dict):
                raise TypeError
        except (ValueError, TypeError, IndexError):
            if self.tools and self.format['type'] == 'text':
                if self.choice == 'required' or self.selected:
                    raise CompatibilityError('Quick 未返回必需的工具调用') from None
                return self._finalize_text_reply(text)
            raise CompatibilityError('Quick 未返回有效 JSON；工具/结构化适配失败') from None
        if self.tools:
            calls = value.get('tool_calls')
            if calls:
                return self._build_tool_calls_message(calls, commentary)
            if self.choice == 'required' or self.selected:
                raise CompatibilityError('Quick 未返回必需的工具调用')
            if not isinstance(value.get('content'),str):
                raise CompatibilityError('Quick 适配回复缺少 content')
            if self.format['type'] == 'text':
                return self._finalize_text_reply(value['content'])
            message['content'] = value['content']
            if self.format['type'] != 'text':
                try:
                    value = json.loads(message['content'])
                except ValueError:
                    raise CompatibilityError('Quick content 不是有效 JSON') from None
        if self.format['type'] == 'json_schema':
            check_instance(value, self.format['json_schema']['schema'])
        return message, finish
