"""Offline tokenizer for the pinned DeepSeek V4.1 Flash CLI request shape."""
from hashlib import sha256
import json


VERSION = 'DeepSeek-V4.1-Flash-1017'
TOKENIZER_SHA256 = 'c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b'


class DeepSeekV4Tokenizer:
    version = VERSION

    def __init__(self, path):
        data = path.read_bytes()
        if sha256(data).hexdigest() != TOKENIZER_SHA256:
            raise ValueError('DeepSeek V4 tokenizer SHA-256 mismatch')
        from tokenizers import Tokenizer
        self._tokenizer = Tokenizer.from_buffer(data)

    def count(self, wire):
        body = json.loads(wire)
        messages = body.get('messages')
        if (body.get('model') != 'deepseek-flash'
                or body.get('thinking') != {'type': 'disabled'}
                or body.get('response_format') != {'type': 'json_object'}
                or body.keys() != {'model', 'messages', 'thinking', 'response_format', 'max_tokens'}
                or not isinstance(messages, list) or len(messages) != 2
                or any(not isinstance(msg, dict) or msg.keys() != {'role', 'content'}
                       or msg['role'] != role or not isinstance(msg['content'], str)
                       for msg, role in zip(messages, ('system', 'user')))):
            raise ValueError('unsupported DeepSeek V4 CLI request shape')
        system, user = (msg['content'] for msg in messages)
        # Official V4.1 Flash chat encoding for two plain text messages; no tools or thinking.
        prompt = f'<｜begin▁of▁sentence｜><｜System｜>{system}<｜User｜>{user}<｜Assistant｜></think>'
        tokens = len(self._tokenizer.encode(prompt, add_special_tokens=False).ids)
        # Preserve the full wire reservation floor. Local tokenization is not server Usage.
        return max(len(wire), tokens)
