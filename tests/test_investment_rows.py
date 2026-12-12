"""Monthly page, savings/investment list: every row says whether money went out (deposit) or came back
(withdrawal). The server sends a positive `amount` and the direction in `dir`. Runs the page's JS under node."""
import json
import os
import shutil
import subprocess

import pytest

PAGE = os.path.join(os.path.dirname(__file__), '..', 'source', 'html', 'Base_template.html')


@pytest.mark.skipif(not shutil.which('node'), reason='node is not installed')
def test_direction_comes_from_dir_not_from_the_sign_of_the_amount():
    with open(PAGE, encoding='utf-8') as f:
        page = f.read()
    start = page.index('function _invRowView(')
    function = page[start:page.index('// INV-ROW-END', start)]
    script = function + ("console.log(JSON.stringify([{amount: 1000, dir: 'out'}, {amount: 50000, dir: 'in'}]"
                         ".map(_invRowView)));")
    out = subprocess.run(['node', '-e', script], capture_output=True, text=True, encoding='utf-8', check=True)
    deposit, withdrawal = json.loads(out.stdout)
    assert deposit == {'dir': 'out', 'tag': 'הפקדה', 'amount': '−₪1,000'}
    assert withdrawal == {'dir': 'in', 'tag': 'משיכה', 'amount': '+₪50,000'}
