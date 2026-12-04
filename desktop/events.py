"""Incremental request events shared by the worker and desktop bridge."""
from copy import deepcopy


def merge_update(record, update):
    append = update.get('responseAppend', '')
    record.update({key: value for key, value in update.items() if key != 'responseAppend'})
    if append:
        record['response'] = record.get('response', '') + append
    return record


class RequestPublisher:
    """Send immutable context once; stream only changed fields and reply suffixes."""
    def __init__(self):
        self.previous = None

    def update(self, record):
        snapshot = {key: value for key, value in record.items() if not key.startswith('_')}
        snapshot['attempts'] = [{key: value for key, value in item.items() if not key.startswith('_')}
                                for item in record.get('attempts', [])]
        previous, self.previous = self.previous, snapshot
        if previous is None:
            return {'type': 'request', 'data': deepcopy(snapshot)}
        changes = {key: value for key, value in snapshot.items()
                   if key != 'response' and (key not in previous or value is not previous[key] and value != previous[key])}
        reply, old_reply = snapshot.get('response', ''), previous.get('response', '')
        if reply != old_reply:
            if reply.startswith(old_reply):
                changes['responseAppend'] = reply[len(old_reply):]
            else:
                changes['response'] = reply
        if not changes:
            return None
        return {'type': 'request-update', 'data': deepcopy({'id': record['id'], **changes})}
