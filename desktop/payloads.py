"""Lossless display/edit mapping for supported conversation protocols."""
from copy import deepcopy
import json


def text(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def display_messages(body):
    result = []
    for field in ('system', 'instructions', 'systemInstruction'):
        if field in body:
            value = body[field]
            if field == 'systemInstruction' and isinstance(value, dict) and 'parts' in value:
                value = value['parts']
            result.append({'role': 'system', 'name': '', 'content': text(value), 'source': field})
    field = 'contents' if 'contents' in body else 'messages' if 'messages' in body else 'input'
    items = body.get(field, [])
    if isinstance(items, str):
        return result + [{'role': 'user', 'name': '', 'content': items, 'source': field}]
    if not isinstance(items, list):
        return result
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        role = item.get('role', 'user' if field == 'contents' else 'tool' if item.get('type', '').endswith('_output') else 'assistant')
        role = 'system' if role == 'developer' else 'assistant' if role == 'model' else role
        if role not in ('system', 'user', 'assistant', 'tool'):
            role = 'tool'
        content = item.get('parts' if field == 'contents' else 'content')
        result.append({'role': role, 'name': str(item.get('name', '')), 'content': text(content if content is not None else item), 'source': f'{field}:{index}'})
    return result


def replay_body(original, messages):
    if not isinstance(messages, list) or len(messages) > 100000:
        raise ValueError('请求上下文格式无效。')
    result = deepcopy(original)
    allowed = {item['source']: item for item in display_messages(original)}
    supplied = {}
    for message in messages:
        source = message.get('source')
        if source not in allowed or source in supplied or not isinstance(message.get('content'), str):
            raise ValueError('上下文来源无效，请重新打开请求详情。')
        supplied[source] = message['content']

    def changed(source, value):
        content = supplied[source]
        if content == allowed[source]['content']:
            return deepcopy(value)
        if isinstance(value, str):
            return content
        try:
            parsed = json.loads(content)
        except ValueError as exc:
            raise ValueError('多模态消息或工具消息需要保持有效的 JSON 格式。') from exc
        if not isinstance(parsed, type(value)):
            raise ValueError('结构化消息的 JSON 类型不能改变。')
        return parsed

    for field in ('system', 'instructions', 'systemInstruction'):
        if field in original:
            if field in supplied:
                value = original[field]
                if field == 'systemInstruction' and isinstance(value, dict) and 'parts' in value:
                    result[field]['parts'] = changed(field, value['parts'])
                else:
                    result[field] = changed(field, value)
            else:
                result.pop(field, None)
    field = 'contents' if 'contents' in original else 'messages' if 'messages' in original else 'input'
    items = original.get(field, [])
    if isinstance(items, str):
        result[field] = supplied.get(field, '')
    elif isinstance(items, list):
        result[field] = []
        for index, item in enumerate(items):
            source = f'{field}:{index}'
            if source not in supplied:
                continue
            edited = deepcopy(item)
            content_field = 'parts' if field == 'contents' else 'content'
            if item.get(content_field) is None:
                edited = changed(source, item)
            else:
                edited[content_field] = changed(source, item[content_field])
            result[field].append(edited)
    if not any(item['role'] == 'user' and item['content'].strip() for item in display_messages(result)):
        raise ValueError('至少保留一条非空用户消息。')
    return result
