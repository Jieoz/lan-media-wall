"""Bounded v1 structural validation shared by wire and durable registry.

Known fields only: additive/unknown v1 fields stay compatible. Type and length
constraints follow JSON Schema's object/string model without a new dependency.
"""

def text(value, *, maximum=256, empty=True):
    return (isinstance(value, str) and (empty or bool(value))
            and len(value) <= maximum and not any(ord(c) < 32 for c in value))


def metadata(p):
    if not isinstance(p, dict):
        return False
    for key in ('device_id', 'controller_id', 'group_id', 'reassign_to',
                'playlist_id', 'push_id', 'prepare_id', 'sync_session_id', 'request_id'):
        if key in p and p[key] is not None and not text(p[key]):
            return False
    for key in ('device_name', 'platform', 'app_version', 'ip', 'last_ip', 'name'):
        if key in p and not text(p[key], maximum=1024):
            return False
    if 'sync' in p and p['sync'] is not None and type(p['sync']) is not bool:
        return False
    if 'screen' in p and p['screen'] is not None:
        s = p['screen']
        if (not isinstance(s, dict) or len(s) > 16
                or any(not text(k, maximum=64) or type(v) is not int
                       or not 0 <= v <= 100000 for k,v in s.items())):
            return False
    if 'capabilities' in p and p['capabilities'] is not None:
        c = p['capabilities']
        if not isinstance(c, list) or len(c) > 128 or not all(text(v) for v in c):
            return False
    return True


def require_metadata(p):
    if not metadata(p):
        raise ValueError('invalid registry metadata')


def require_id(value):
    if not text(value, empty=False):
        raise ValueError('invalid registry identifier')
