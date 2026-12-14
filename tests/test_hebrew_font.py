"""Hebrew at weight 800/900 showed in a serif font on Windows: the body font (IBM Plex Sans) has no
Hebrew, and the next one, Segoe UI, has none in its "Black" weight. design-system.css therefore gives
Hebrew its own family that stops at Segoe UI Bold."""
import os
import re

CSS = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        'source', 'html', 'design-system.css'), encoding='utf-8').read()


def _hebrew_faces():
    faces = []
    for block in re.findall(r'@font-face\s*\{([^}]*)\}', CSS):
        if "'Hebrew UI'" in block:
            low, high = map(int, re.search(r'font-weight:\s*(\d+)\s+(\d+)', block).groups())
            faces.append((low, high, block))
    return faces


def test_hebrew_family_comes_before_segoe_in_the_body_font():
    stack = re.search(r'--font-body:\s*([^;]+);', CSS).group(1)
    assert stack.index("'IBM Plex Sans'") < stack.index("'Hebrew UI'") < stack.index("'Segoe UI'")


def test_every_weight_has_a_face_and_the_heavy_ones_stop_at_bold():
    faces = _hebrew_faces()
    for weight in range(100, 1000, 100):
        matching = [block for low, high, block in faces if low <= weight <= high]
        assert len(matching) == 1, weight
        assert 'U+0590-05FF' in matching[0], weight
        if weight >= 700:
            assert "local('Segoe UI Bold')" in matching[0], weight
