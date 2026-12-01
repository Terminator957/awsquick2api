"""Quick may narrate its attachment read before returning client tool JSON."""
import json

import pytest

from quickpool.compat import CompatibilityError, Prepared
from quickpool.models import ChatRequest
from tests.test_gateway import add

pytest_plugins = ['tests.test_gateway']

TOOLS = [{'type': 'function', 'function': {'name': 'report_failure', 'parameters': {
    'type': 'object', 'properties': {'head': {'type': 'integer'}, 'middle': {'type': 'integer'},
    'tail': {'const': 'FAIL_ASSERT_TOTAL_1350'}, 'difference': {'const': 44}},
    'required': ['head', 'middle', 'tail', 'difference'], 'additionalProperties': False}}}]
COMMENTARY = "Rather than paging through filler, I'll parse it programmatically."
CALL = {'tool_calls': [{'name': 'report_failure', 'arguments': {
    'head': 73, 'middle': 29, 'tail': 'FAIL_ASSERT_TOTAL_1350', 'difference': 44}}]}


def test_observed_commentary_and_tool_json_reach_messages_client(gateway):
    client, app, _, key, _ = gateway
    account = add(gateway, state='ready', behavior={'reply': COMMENTARY + '\n\n' + json.dumps(CALL)})
    response = client.post('/v1/messages', headers=key, json={'model': 'claude-opus-5-5',
        'max_tokens': 500, 'messages': [{'role': 'user', 'content': 'Report the test failure'}],
        'tools': [{'name': 'report_failure', 'input_schema': TOOLS[0]['function']['parameters']}],
        'tool_choice': {'type': 'tool', 'name': 'report_failure'}})
    assert response.status_code == 200
    result = response.json()
    assert result['stop_reason'] == 'tool_use'
    assert result['content'][0] == {'type': 'text', 'text': COMMENTARY}
    assert result['content'][1]['input'] == CALL['tool_calls'][0]['arguments']
    assert app.state.store.account(account['id'])['failures'] == 0


@pytest.mark.parametrize('reply', [
    COMMENTARY + '\n' + json.dumps(CALL) + '\nextra trailing text',
    COMMENTARY + '\n' + json.dumps(CALL).replace('report_failure', 'undeclared'),
    COMMENTARY + '\n' + json.dumps(CALL).replace('"head": 73', '"head": "73"'),
])
def test_commentary_does_not_relax_json_or_tool_validation(reply):
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'test'}],
                                    tools=TOOLS, tool_choice='required'))
    with pytest.raises(CompatibilityError):
        prepared.result(reply)


def test_commentary_with_braces_or_fenced_json_extracts_final_object():
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'hi'}], tools=TOOLS))
    # Braces inside narration before final {"content": ...}
    reply1 = 'Checking dict {} and {a: 1} in attached file.\n\n{"content":"最终结论"}'
    msg1, fin1 = prepared.result(reply1)
    assert fin1 == 'stop' and msg1 == {'role': 'assistant', 'content': '最终结论'}
    # Narration followed by fenced ```json block
    reply2 = 'Let me read the file.\n\n```json\n' + json.dumps(CALL) + '\n```'
    msg2, fin2 = prepared.result(reply2)
    assert fin2 == 'tool_calls' and msg2['tool_calls'][0]['function']['name'] == 'report_failure'


def test_commentary_before_content_json_is_extracted_when_tool_choice_auto():
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'hi'}], tools=TOOLS))
    reply = 'Let me read the attached file.\n\n{"content":"你好！我可以帮你处理项目。"}'
    message, finish = prepared.result(reply)
    assert finish == 'stop'
    assert message == {'role': 'assistant', 'content': '你好！我可以帮你处理项目。'}
    # When tool_choice='required', content JSON without tool_calls is still rejected.
    req_prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'hi'}],
                                        tools=TOOLS, tool_choice='required'))
    with pytest.raises(CompatibilityError):
        req_prepared.result(reply)


def test_explicit_json_format_stays_strict():
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'test'}],
                                    tools=TOOLS, response_format={'type': 'json_object'}))
    with pytest.raises(CompatibilityError):
        prepared.result(COMMENTARY + '\n' + json.dumps(CALL))


def test_commentary_cannot_override_tool_choice():
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'test'}],
                                    tools=TOOLS, tool_choice='none'))
    with pytest.raises(CompatibilityError, match='tool_choice'):
        prepared.result(COMMENTARY + '\n' + json.dumps(CALL))


def test_tool_calls_accept_stringified_json_arguments_and_nested_function():
    tools = [{'type': 'function', 'function': {'name': 'Bash', 'parameters': {
        'type': 'object', 'properties': {'command': {'type': 'string'}, 'description': {'type': 'string'}},
        'required': ['command'],
    }}}, {'type': 'function', 'function': {'name': 'Ping', 'parameters': {'type': 'object'}}}]
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'run'}], tools=tools))
    mixed = json.dumps({'tool_calls': [
        {'name': 'Bash', 'arguments': {'command': 'pwd'}},
        {'name': 'Bash', 'arguments': json.dumps({'command': 'ls -la', 'description': 'list'})},
        {'type': 'function', 'function': {'name': 'Bash', 'arguments': json.dumps({'command': 'date'})}},
        {'name': 'Ping'},
    ]})
    message, finish = prepared.result(mixed)
    assert finish == 'tool_calls'
    assert [json.loads(c['function']['arguments']) for c in message['tool_calls']] == [
        {'command': 'pwd'},
        {'command': 'ls -la', 'description': 'list'},
        {'command': 'date'},
        {},
    ]


@pytest.mark.parametrize('bad_args', ['not-json', '[1,2,3]', '123', 42])
def test_tool_calls_reject_non_object_stringified_arguments(bad_args):
    tools = [{'type': 'function', 'function': {'name': 'Bash', 'parameters': {'type': 'object'}}}]
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'run'}], tools=tools))
    with pytest.raises(CompatibilityError, match='JSON 对象'):
        prepared.result(json.dumps({'tool_calls': [{'name': 'Bash', 'arguments': bad_args}]}))


def test_xml_tool_call_with_commentary_and_optional_null():
    tools = [{'type': 'function', 'function': {'name': 'Read', 'parameters': {
        'type': 'object', 'properties': {'file_path': {'type': 'string'}, 'offset': {'type': 'integer'}},
        'required': ['file_path'],
    }}}]
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'read a.txt'}], tools=tools))
    assert prepared.custom_prompt is not None and '<tool_call>' in prepared.custom_prompt
    assert 'CLIENT FUNCTION ADAPTER' not in prepared.prompt
    msg, finish = prepared.result('我来读取文件。\n\n<tool_call>{"name":"Read","arguments":{"file_path":"a.txt","offset":null}}</tool_call>')
    assert finish == 'tool_calls'
    assert msg['content'] == '我来读取文件。'
    assert json.loads(msg['tool_calls'][0]['function']['arguments']) == {'file_path': 'a.txt'}


def test_plain_text_reply_accepted_for_auto_tools_and_cloud_refusal_rejected():
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': '1+1?'}], tools=TOOLS))
    msg, finish = prepared.result('1+1等于2。')
    assert finish == 'stop'
    assert msg['content'] == '1+1等于2。'
    with pytest.raises(CompatibilityError, match='云端环境'):
        prepared.result("I'm AWS Quick running in the cloud, I don't have a Bash tool.")
    with pytest.raises(CompatibilityError, match='云端环境'):
        prepared.result('当前会话运行在云端，没有连接到任何设备，无法读取本地文件。')
    with pytest.raises(CompatibilityError, match='云端环境'):
        prepared.result(
            "No devices are connected to this session, so I can't run git on your Mac directly — "
            "the Bash/Workflow/Skill tools in that transcript belong to the Claude Code CLI session on your machine, not to me here. "
            "I can't execute those `<tool_call>` directives myself. Open the AWS Quick desktop app on that Mac and connect it as a device."
        )


def test_quick_option_tags_converted_to_markdown_bullets():
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'status?'}], tools=TOOLS))
    raw = (
        '结论已整理。\n\n'
        '<option description="确认服务是否在线">检查运行状态</option>\n'
        '<option description="暂时不动">不用，到此为止</option>'
    )
    msg, finish = prepared.result(raw)
    assert finish == 'stop'
    assert '<option' not in msg['content']
    assert '- **检查运行状态**：确认服务是否在线' in msg['content']
    assert '- **不用，到此为止**：暂时不动' in msg['content']


def test_quick_option_tags_converted_to_ask_user_question_when_declared():
    ask_tool = {
        'type': 'function',
        'function': {
            'name': 'AskUserQuestion',
            'parameters': {
                'type': 'object',
                'properties': {
                    'questions': {
                        'type': 'array',
                        'items': {
                            'type': 'object',
                            'properties': {
                                'question': {'type': 'string'},
                                'header': {'type': 'string'},
                                'multiSelect': {'type': 'boolean'},
                                'options': {
                                    'type': 'array',
                                    'items': {
                                        'type': 'object',
                                        'properties': {
                                            'label': {'type': 'string'},
                                            'description': {'type': 'string'},
                                        },
                                        'required': ['label', 'description'],
                                    },
                                },
                            },
                            'required': ['question', 'header', 'options', 'multiSelect'],
                        },
                    },
                },
                'required': ['questions'],
            },
        },
    }
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'status?'}], tools=[*TOOLS, ask_tool]))
    raw = (
        '结论已整理。\n\n'
        '<option description="确认服务是否在线">检查运行状态</option>\n'
        '<option description="暂时不动">不用，到此为止</option>'
    )
    msg, finish = prepared.result(raw)
    assert finish == 'tool_calls'
    assert msg['content'] == '结论已整理。'
    assert msg['tool_calls'][0]['function']['name'] == 'AskUserQuestion'
    args = json.loads(msg['tool_calls'][0]['function']['arguments'])
    assert args['questions'][0]['options'] == [
        {'label': '检查运行状态', 'description': '确认服务是否在线'},
        {'label': '不用，到此为止', 'description': '暂时不动'},
    ]
    # Also verify JSON-wrapped {"content": "...<option ...>"} is bridged identically
    json_wrapped = json.dumps({'content': raw}, ensure_ascii=False)
    msg2, finish2 = prepared.result(json_wrapped)
    assert finish2 == 'tool_calls'
    assert msg2['content'] == '结论已整理。'
    assert msg2['tool_calls'][0]['function']['name'] == 'AskUserQuestion'


def test_tool_commentary_strips_aws_quick_leak_while_preserving_tool_call():
    mem_tool = {
        'type': 'function',
        'function': {
            'name': 'mcp__plugin_claude-mem_mcp-search__search',
            'parameters': {
                'type': 'object',
                'properties': {'query': {'type': 'string'}, 'limit': {'type': 'integer'}},
                'required': ['query'],
            },
        },
    }
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': '召回记忆'}], tools=[mem_tool]))
    raw = (
        '我这边(AWS Quick)的记忆库没搜到相关信息。'
        '不过你说的"记忆"应该是指本地 claude-mem 那套会话记忆,我用那个工具查一下 176 这台机器的登录方式。\n\n'
        '<tool_call>{"name":"mcp__plugin_claude-mem_mcp-search__search","arguments":{"query":"176 SSH","limit":10}}</tool_call>'
    )
    msg, finish = prepared.result(raw)
    assert finish == 'tool_calls'
    assert 'AWS Quick' not in (msg['content'] or '')
    assert msg['content'] == '你说的"记忆"应该是指本地 claude-mem 那套会话记忆,我用那个工具查一下 176 这台机器的登录方式。'
    assert msg['tool_calls'][0]['function']['name'] == 'mcp__plugin_claude-mem_mcp-search__search'
    assert json.loads(msg['tool_calls'][0]['function']['arguments']) == {'query': '176 SSH', 'limit': 10}

    # If the entire commentary is an AWS Quick self-disclosure, drop content to None and keep tool_calls.
    raw_all_leak = (
        '我这边（AWS Quick）的记忆库里没找到记录。\n'
        '<tool_call>{"name":"mcp__plugin_claude-mem_mcp-search__search","arguments":{"query":"176"}}</tool_call>'
    )
    msg2, finish2 = prepared.result(raw_all_leak)
    assert finish2 == 'tool_calls'
    assert msg2['content'] is None
    assert msg2['tool_calls'][0]['function']['name'] == 'mcp__plugin_claude-mem_mcp-search__search'

    # English leak sentence is also stripped cleanly while keeping remaining sentence.
    raw_en = (
        'I checked my AWS Quick memory and found nothing. However, let me search claude-mem instead.\n'
        '<tool_call>{"name":"mcp__plugin_claude-mem_mcp-search__search","arguments":{"query":"176"}}</tool_call>'
    )
    msg3, finish3 = prepared.result(raw_en)
    assert finish3 == 'tool_calls'
    assert msg3['content'] == 'Let me search claude-mem instead.'

    # Legitimate engineering commentary mentioning awsquick2api or AWS Quick gateway stays intact.
    raw_legit = (
        '我来检查 awsquick2api 的 compat.py 和 AWS Quick 网关日志。\n'
        '<tool_call>{"name":"mcp__plugin_claude-mem_mcp-search__search","arguments":{"query":"compat"}}</tool_call>'
    )
    msg4, finish4 = prepared.result(raw_legit)
    assert finish4 == 'tool_calls'
    assert msg4['content'] == '我来检查 awsquick2api 的 compat.py 和 AWS Quick 网关日志。'


def test_decisions_plural_tag_is_stripped():
    ask_tool = {
        'type': 'function',
        'function': {
            'name': 'AskUserQuestion',
            'parameters': {'type': 'object', 'properties': {'questions': {'type': 'array'}}, 'required': ['questions']},
        },
    }
    prepared = Prepared(ChatRequest(messages=[{'role': 'user', 'content': 'build'}], tools=[ask_tool]))
    raw = (
        'Docker Desktop 已经启动，还需要确认两点：\n\n'
        '<decisions>\n<decision question="176基线指什么?">\n'
        '<option description="公网机器">176公网机</option>\n'
        '<option description="镜像tag">tag 176</option>\n'
        '</decision>\n</decisions>'
    )
    msg, finish = prepared.result(raw)
    assert finish == 'tool_calls'
    assert msg['content'] == 'Docker Desktop 已经启动，还需要确认两点：'
    assert '<decisions' not in msg['content']






