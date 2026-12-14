import sys
import os

import pytest

# Add the project root to the Python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Add the source directory to the Python path
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'source'))


@pytest.fixture(autouse=True)
def _page_status_in_tmp(tmp_path, monkeypatch):
    """DataBase.commit_changes writes the page status file: keep tests off the real Outputs/page_status.json."""
    import page_status
    monkeypatch.setattr(page_status, '_STATUS_FILE', str(tmp_path / 'page_status.json'))
    monkeypatch.setattr(page_status, '_state', {'last_db_change': 0.0, 'months': {}})
