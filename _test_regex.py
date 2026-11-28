# -*- coding: utf-8 -*-
import re

RE_WINPATH = re.compile(
    r'(?<![A-Za-z0-9_])[DdGg]:[\\/]'
    r'[^\s"\'`(){}\[\]<>|,;!？。，、；：“”]*')

tests = [
    'python D:/hermes-data/scripts/foo.py --flag x',
    'path = "D:\\hermes-data\\secrets.env"',
    'x = D:\\hermes-data\\plugins end',
    'see D:/hermes-data/plugins。',
    'x = https://example.com/d:/not-a-path',
    "'G:/research-loop/workspace/持续学习_台账法_接手_Hermes/ROUNDS/R17'",
    '(see D:/x/y/z, more)',
    'D:/foo/bar.txt.',
    'cwd=D:/x/y;next',
    'yaml "D:\\\\hermes-data\\\\secrets.envxxx"',
]
for t in tests:
    ms = [m.group(0) for m in RE_WINPATH.finditer(t)]
    print(repr(t), '=>', ms)
