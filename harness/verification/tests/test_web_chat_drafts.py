"""Each session keeps its own input draft."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_draft_switches_with_session():
    page = Path(__file__).parents[2] / 'tools/web_chat/page.py'
    source = page.read_text(encoding='utf-8')
    start = source.index("let draftOwner = '';")
    end = source.index("let streamCursor = '';")
    script = "const input = {value: '', style: {}, scrollHeight: 42};\n" + \
        source[start:end] + """
const seen = {};
applyDraft('s1');
input.value = 'draft-one'; rememberDraft();
seen.s1 = input.value;
applyDraft('s2');
seen.s2_initial = input.value;
input.value = 'draft-two'; rememberDraft();
applyDraft('s1');
seen.s1_back = input.value;
applyDraft('s2');
seen.s2_back = input.value;
console.log(JSON.stringify(seen));
"""
    output = subprocess.check_output(['node', '-'], input=script.encode()).decode()
    seen = json.loads(output)
    assert seen == {
        's1': 'draft-one', 's2_initial': '',
        's1_back': 'draft-one', 's2_back': 'draft-two',
    }
