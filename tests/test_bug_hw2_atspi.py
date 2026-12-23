import json
import struct
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

from assistant import _observation_linux, observation


class Node:
    def __init__(self, rect, *children, name='', role='frame', window_rect=None,
                 states=('active', 'showing'), component=True):
        self.rect = rect
        self.window_rect = rect if window_rect is None else window_rect
        self.children, self.name, self.role = children, name, role
        self.states, self.component = states, component

    def get_state_set(self):
        return NS(contains=self.states.__contains__)

    def get_component_iface(self):
        return self if self.component else None

    def get_extents(self, coord_type):
        assert coord_type in ('screen', 'window')
        rect = self.rect if coord_type == 'screen' else self.window_rect
        return NS(**dict(zip(('x', 'y', 'width', 'height'), rect)))

    def get_role(self):
        return self.role

    get_role_name = get_role

    def get_name(self):
        return self.name

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, i):
        return self.children[i]


@pytest.fixture
def capture_tree(monkeypatch, capsys):
    def capture(*windows, at=(-600, 250), output_bounds=(-1280, 0, 1280, 720),
                helper_output=None):
        app = Node(None, *windows)
        app.get_process_id = lambda: 42
        atspi = NS(init=lambda: None, get_desktop=lambda _: Node(None, app),
                   CoordType=NS(SCREEN='screen', WINDOW='window'),
                   StateType=NS(ACTIVE='active', SHOWING='showing'),
                   Role=NS(PASSWORD_TEXT='password text'))
        monkeypatch.setitem(sys.modules, 'gi', NS(require_version=lambda *_: None))
        monkeypatch.setitem(sys.modules, 'gi.repository', NS(Atspi=atspi))

        def run(args):
            if args[0] == 'hyprctl':
                return json.dumps({'pid': 42, 'at': list(at), 'size': [300, 166]})
            monkeypatch.setattr(sys, 'argv', args[1:])
            assert _observation_linux.atspi() == 0
            captured = capsys.readouterr()
            if helper_output is not None:
                helper_output.append(captured.out + captured.err)
            return captured.out

        monkeypatch.setattr(observation, '_run', run)
        output = observation.Output('test', output_bounds, 1)
        png = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'
               + struct.pack('>II', output_bounds[2], output_bounds[3]))
        frame, _ = observation.capture(desktop=lambda: ('focus', output, 1),
                                       screenshot=lambda *_: png)
        return frame

    return capture


def test_bug_hw2_relative_tree_reaches_ground(capture_tree):
    frame = capture_tree(Node((0, 0, 300, 166),
                              Node((210, 120, 75, 32), name='Cancel'),
                              Node((30, 60, 210, 32), name='Entry', role='password text')))
    assert frame.elements[0].bounds == (-600, 250, 300, 166)
    resolution = observation.ground(frame, observation.semantic_target(frame, 'Cancel'))
    assert resolution.bbox == (-390, 370, 75, 32)
    assert resolution.point == (-352.5, 386)
    assert observation.semantic_target(frame, 'Nonexistent label') is None
    assert frame.elements[2].bounds == (-570, 310, 210, 32)
    assert observation.semantic_target(frame, 'Entry') is None


def test_bug_hw2_screen_tree_unchanged(capture_tree):
    frame = capture_tree(Node((-600, 250, 300, 166),
                              Node((0, 0, 75, 32), name='Cancel',
                                   window_rect=(210, 120, 75, 32))))
    resolution = observation.ground(frame, observation.semantic_target(frame, 'Cancel'))
    assert resolution.bbox == (-390, 370, 75, 32)


@pytest.mark.parametrize(('rects', 'counts'), [
    ([(0, 0, 309, 166)], '{"size_mismatch": 1}'),
    ([(0, 9, 300, 166)], '{"origin_mismatch": 1}'),
    ([(0, 0, 300, 166), (-600, 250, 300, 166)], '{"ambiguous": 2}'),
])
def test_bug_hw2_rejected_windows_are_journaled(capture_tree, journal_stream, rects, counts):
    frame = capture_tree(*(Node(rect, name='Private title') for rect in rects))
    assert frame.elements == ()
    assert frame.incomplete == 'window-unresolved'
    assert observation.ground(frame, {
        'kind': 'bbox', 'x': .5, 'y': .5, 'w': .1, 'h': .1,
        'confidence': .9, 'label': 'button', 'frame_id': frame.frame_id,
        'snapshot_id': frame.snapshot_id,
    }) is None
    line = journal_stream.getvalue()
    assert f'observation.atspi.windows - - rejected {counts}' in line
    assert 'Private title' not in line


@pytest.mark.parametrize('rect', [
    (8, -8, 308, 158),
    (-8, 8, 292, 174),
    (-592, 242, 308, 158),
    (-608, 258, 292, 174),
])
def test_bug_hw2_tolerance_boundary_preserves_exact_translation(capture_tree, rect):
    relative = abs(rect[0]) <= 8 and abs(rect[1]) <= 8
    child = Node((0, 0, 75, 32), name='Cancel', window_rect=(210, 120, 75, 32))
    frame = capture_tree(Node(rect, child))
    dx, dy = (-600, 250) if relative else (0, 0)
    # Do not snap a nearly-zero origin or resize a toolkit rectangle.
    assert frame.elements[0].bounds == (rect[0] + dx, rect[1] + dy, *rect[2:])
    resolution = observation.ground(frame, observation.semantic_target(frame, 'Cancel'))
    assert resolution.bbox == (rect[0] + dx + 210, rect[1] + dy + 120, 75, 32)


@pytest.mark.parametrize('rect', [
    (0, 0, 291, 166), (0, 0, 300, 175), (0, 0, 300, 157),
    (0, 0, 0, 166), (0, 0, 300, -1),
    (-600, 250, 309, 166), (-600, 250, 300, 175),
])
def test_bug_hw2_size_mismatch_fails_closed(capture_tree, journal_stream, rect):
    frame = capture_tree(Node(rect, Node((210, 120, 75, 32), name='Cancel')))
    assert frame.elements == ()
    assert '"size_mismatch": 1' in journal_stream.getvalue()


@pytest.mark.parametrize('rects', [
    [(0, 0, 300, 166)] * 2,
    [(-600, 250, 300, 166)] * 2,
])
def test_bug_hw2_same_coordinate_mode_still_ambiguous(capture_tree, journal_stream, rects):
    frame = capture_tree(*(Node(rect, Node((210, 120, 75, 32), name='Cancel'))
                           for rect in rects))
    assert frame.elements == ()
    assert '"ambiguous": 2' in journal_stream.getvalue()


def test_bug_hw2_rejection_counts_do_not_discard_unique_valid_window(capture_tree, journal_stream):
    frame = capture_tree(
        Node((0, 0, 300, 166), Node((210, 120, 75, 32), name='Cancel')),
        Node((0, 0, 309, 166), name='Private size mismatch'),
        Node((100, 100, 300, 166), name='Private origin mismatch'),
        Node((0, 0, 300, 166), states=('showing',)),
        Node((0, 0, 300, 166), component=False),
    )
    resolution = observation.ground(frame, observation.semantic_target(frame, 'Cancel'))
    assert resolution.bbox == (-390, 370, 75, 32)
    assert ('{"inactive": 1, "no_component": 1, "origin_mismatch": 1, '
            '"size_mismatch": 1}') in journal_stream.getvalue()
    assert 'Private' not in journal_stream.getvalue()


def test_bug_hw2_missing_window_is_journaled(capture_tree, journal_stream):
    frame = capture_tree()
    assert frame.elements == () and frame.incomplete == 'window-unresolved'
    assert '"no_pid_windows": 1' in journal_stream.getvalue()


@pytest.mark.parametrize('error', [
    OSError('Private helper path'),
    subprocess.CalledProcessError(1, 'Private command', stderr='Private helper output'),
    subprocess.TimeoutExpired('Private command', 3),
])
def test_bug_hw2_helper_failure_is_journaled_without_private_details(
        monkeypatch, journal_stream, error):
    output = observation.Output('test', (0, 0, 1280, 720), 1)
    png = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + struct.pack('>II', 1280, 720)
    # Use the real _elements entry point through a failing subprocess boundary.
    def run(_args):
        raise error

    monkeypatch.setattr(observation, '_run', run)
    frame, _ = observation.capture(desktop=lambda: ('focus', output, 1),
                                   screenshot=lambda *_: png)
    assert frame.elements == ()
    # A failed helper is a failed read: the frame says so and grounding
    # refuses every target (issue #240), while the journal keeps only the
    # exception TYPE.
    assert frame.incomplete == 'read-error'
    assert observation.semantic_target(frame, 'anything') is None
    assert observation.ground(frame, {'kind': 'bbox', 'x': .5, 'y': .5, 'w': .1,
                                      'h': .1, 'confidence': .9, 'label': 'button',
                                      'frame_id': frame.frame_id,
                                      'snapshot_id': frame.snapshot_id}) is None
    assert (f'observation.atspi.snapshot - - unavailable {type(error).__name__}'
            in journal_stream.getvalue())
    assert 'Private' not in journal_stream.getvalue()


def test_bug_hw2_nested_relative_rects_and_sensitive_overlap(capture_tree):
    frame = capture_tree(Node((0, 0, 300, 166),
        Node((10, 40, 280, 110),
             Node((210, 120, 75, 32), name='Cancel'),
             Node((30, 60, 210, 32), name='Entry', role='password text'),
             Node((30, 60, 210, 32), name='Obscured control'),
             Node((-2147483648, 0, 20, 20), name='Invalid sentinel'))))
    assert [e.bounds for e in frame.elements] == [
        (-600, 250, 300, 166), (-590, 290, 280, 110),
        (-390, 370, 75, 32), (-570, 310, 210, 32), (-570, 310, 210, 32),
    ]
    target = observation.semantic_target(frame, 'Cancel')
    assert observation.ground(frame, target).point == (-352.5, 386)
    assert observation.ground(frame, {**target, 'confidence': .29}) is None
    assert observation.ground(frame, {**target, 'snapshot_id': 'stale'}) is None
    assert observation.semantic_target(frame, 'Entry') is None
    assert observation.ground(frame, observation.semantic_target(frame, 'Obscured control')) is None


def test_bug_hw2b_dialog_button_and_contained_label_resolve_to_button(capture_tree):
    label = Node((0, 0, 54, 20), name='Cancel', role='label',
                 window_rect=(212, 108, 54, 20))
    button = Node((0, 0, 80, 36), label, name='Cancel', role='push button',
                  window_rect=(200, 100, 80, 36))
    inner_panel = Node((0, 0, 280, 130), button, name='Button panel', role='panel',
                       window_rect=(10, 20, 280, 130))
    panel = Node((0, 0, 290, 146), inner_panel, name='Dialog panel', role='panel',
                 window_rect=(5, 10, 290, 146))
    # Every node's SCREEN extents are origin-based, matching the owner's dump.
    frame = capture_tree(Node((0, 0, 300, 166), panel,
                              name='Zenity dialog', role='dialog'),
                         at=(811, 475), output_bounds=(0, 0, 1280, 720))

    matches = [element for element in frame.elements if element.name == 'Cancel']
    assert len(matches) == 2
    button_element = next(element for element in matches if element.role == 'push button')
    target = observation.semantic_target(frame, 'Cancel')
    assert target['id'] == button_element.id
    resolution = observation.ground(frame, target)
    assert resolution.bbox == (1011, 575, 80, 36)
    assert resolution.bbox == button_element.bounds


def test_bug_hw2b_separate_same_name_buttons_remain_ambiguous(capture_tree):
    first = Node((0, 0, 100, 30), name='Cancel', role='push button',
                 window_rect=(20, 50, 100, 30))
    second = Node((0, 0, 100, 30), name='Cancel', role='push button',
                  window_rect=(160, 50, 100, 30))
    panel = Node((0, 0, 300, 166), first, second, name='Dialog panel', role='panel',
                 window_rect=(0, 0, 300, 166))
    frame = capture_tree(Node((0, 0, 300, 166), panel, name='Zenity dialog', role='dialog'))

    assert observation.semantic_target(frame, 'Cancel') is None


def test_bug_hw2b_descendant_escape_rejects_frame_and_journals_reason(
        capture_tree, journal_stream):
    outside = Node((0, 0, 30, 30), name='Outside control', role='push button',
                   window_rect=(280, 145, 30, 30))
    frame = capture_tree(Node((0, 0, 300, 166), outside, name='Zenity dialog', role='dialog'))

    assert frame.elements == ()
    assert ('observation.atspi.windows - - rejected '
            '{"descendant_outside_window": 1}') in journal_stream.getvalue()
    assert 'Outside control' not in journal_stream.getvalue()


# ---------------------------------------------------------------------------
# issue #240 — the one-shot read fails closed on every cap and unreadable node
# ---------------------------------------------------------------------------
def _bbox(frame, x, y, w, h, label="field"):
    return {"kind": "bbox", "x": x, "y": y, "w": w, "h": h, "confidence": 0.9,
            "label": label, "frame_id": frame.frame_id,
            "snapshot_id": frame.snapshot_id}


def _assert_refuses_everywhere(frame):
    """No element, pixel or semantic target may ground on an incomplete frame."""
    assert observation.semantic_target(frame, "Button 0") is None
    assert observation.ground(frame, _bbox(frame, .55, .43, .16, .05)) is None
    element_target = {"kind": "element", "id": "0", "confidence": 1,
                      "frame_id": frame.frame_id, "snapshot_id": frame.snapshot_id}
    assert observation.ground(frame, element_target) is None
    assert observation.ground(frame, dict(element_target, confidence=0.99)) is None


def test_hw2c_row_cap_fails_closed_before_a_password_tombstone(
        capture_tree, journal_stream):
    """The issue #240 fake: buttons fill the 150-row cap, then a password.

    The old read silently dropped the rows past the cap (returning 150 rows,
    zero sensitive tombstones and empty rejections); a vision target could
    then miss the password overlap. The read now fails closed instead of
    shipping a partial element list. With 151 children the child-cap fires
    first (see the child-cap test); here the walk reaches the password and
    the row cap rejects the read.
    """
    buttons = [Node((5 + (i % 10) * 29, 5 + (i // 10) * 10, 25, 12),
                    name=f"Button {i}") for i in range(149)]
    password = Node((30, 60, 210, 32), name="hunter2", role="password text")
    frame = capture_tree(Node((0, 0, 300, 166), *buttons, password,
                              name="Zenity", role="dialog"))

    assert frame.incomplete == "node-cap"
    assert frame.elements == ()
    _assert_refuses_everywhere(frame)
    line = journal_stream.getvalue()
    assert "observation.atspi.snapshot - - incomplete node-cap" in line
    assert "hunter2" not in line


def test_hw2c_child_cap_fails_closed(capture_tree, journal_stream):
    children = [Node((10, 10, 20, 10), name=f"B{i}") for i in range(151)]
    frame = capture_tree(Node((0, 0, 300, 166), *children, name="Zenity"))
    assert frame.incomplete == "child-cap"
    assert frame.elements == ()
    _assert_refuses_everywhere(frame)
    assert "incomplete child-cap" in journal_stream.getvalue()


def test_hw2c_visit_cap_fails_closed(capture_tree, journal_stream):
    # Hidden rows (not SHOWING) cost visits but emit no rows: the tree blows
    # the 1000-visit budget while staying far under the row cap.
    hidden = [Node((10, 10, 20, 10), name="h", states=()) for _ in range(140)]
    panels = [Node((10, 10, 280, 20), *hidden, name="P") for _ in range(8)]
    frame = capture_tree(Node((0, 0, 300, 166), *panels, name="Zenity"))
    assert frame.incomplete == "visit-cap"
    assert frame.elements == ()
    _assert_refuses_everywhere(frame)
    assert "incomplete visit-cap" in journal_stream.getvalue()


def test_hw2c_null_child_fails_closed(capture_tree, journal_stream):
    # AT-SPI returns NULL when a child lookup fails; skipping it silently
    # could hide a password field below.
    frame = capture_tree(Node((0, 0, 300, 166), None, name="Zenity"))
    assert frame.incomplete == "read-error"
    assert frame.elements == ()
    _assert_refuses_everywhere(frame)
    assert "incomplete read-error" in journal_stream.getvalue()


def test_hw2c_failed_name_read_fails_closed(capture_tree, journal_stream):
    class Exploding(Node):
        def get_name(self):
            raise RuntimeError("read failed")

    child = Exploding((10, 10, 40, 20), name="Private", role="push button")
    frame = capture_tree(Node((0, 0, 300, 166), child, name="Zenity"))
    assert frame.incomplete == "read-error"
    assert frame.elements == ()
    _assert_refuses_everywhere(frame)
    line = journal_stream.getvalue()
    assert "incomplete read-error" in line
    assert "Private" not in line


def test_hw2c_descendant_escape_marks_the_frame_incomplete(capture_tree):
    outside = Node((280, 145, 30, 30), name="Outside control", role="push button")
    frame = capture_tree(Node((0, 0, 300, 166), outside,
                              name="Zenity", role="dialog"))
    assert frame.incomplete == "tree-escape"
    assert frame.elements == ()
    _assert_refuses_everywhere(frame)


def test_hw2c_at_cap_tree_is_complete_and_still_refuses_the_password(capture_tree):
    """Exactly 150 rows (window + 148 buttons + password): complete, and the
    password tombstone still protects the pixel lane."""
    buttons = [Node((5 + (i % 10) * 29, 5 + (i // 10) * 10, 25, 12),
                    name=f"Button {i}") for i in range(148)]
    password = Node((30, 60, 210, 32), name="hunter2", role="password text")
    frame = capture_tree(Node((0, 0, 300, 166), *buttons, password,
                              name="Zenity", role="dialog"))

    assert frame.incomplete == ""
    assert len(frame.elements) == 150  # window + 149 children
    tombstone = frame.elements[-1]
    assert tombstone.sensitive is True
    assert tombstone.name == ""
    assert tombstone.role == "password text"

    target = observation.semantic_target(frame, "Button 0")
    assert target is not None
    assert observation.ground(frame, target) is not None

    # A pixel target over the password rect (-570, 310, 210, 32) of the
    # default output still refuses through the sensitive-overlap check.
    password_screen = (-570, 310, 210, 32)
    ox, oy, ow, oh = (-1280, 0, 1280, 720)
    over_password = _bbox(
        frame,
        (password_screen[0] - ox) / ow, (password_screen[1] - oy) / oh,
        password_screen[2] / ow, password_screen[3] / oh,
        label="field",
    )
    assert observation.ground(frame, over_password) is None


def test_bug_hw2b_sensitive_subtree_is_geometry_only_and_still_refused(capture_tree):
    label = Node((0, 0, 54, 20), name='Field', role='label',
                 window_rect=(212, 108, 54, 20))
    password = Node((0, 0, 80, 36), label, name='Field', role='password text',
                    window_rect=(200, 100, 80, 36))
    frame = capture_tree(Node((0, 0, 300, 166), password, name='Zenity dialog', role='dialog'))

    assert observation.semantic_target(frame, 'Field') is None
    assert len(frame.elements) == 2  # window + tombstone; no contained label
    password_element = frame.elements[1]
    assert password_element.name == ''
    target = {'kind': 'element', 'id': password_element.id, 'confidence': 1,
              'frame_id': frame.frame_id, 'snapshot_id': frame.snapshot_id}
    assert observation.ground(frame, target) is None


@pytest.mark.parametrize('component', [True, False])
def test_watch_build_1_password_never_reads_content(
        capture_tree, journal_stream, component):
    accesses = []
    canary = 'WATCH-BUILD-1-PRIVATE-CANARY'

    class Password(Node):
        def forbidden(self, *args):
            accesses.append(canary)
            raise AssertionError(canary)

        get_name = get_description = get_text = get_value = forbidden
        get_text_iface = get_editable_text_iface = get_value_iface = forbidden
        get_role_name = get_child_count = get_child_at_index = forbidden

    password = Password((30, 60, 210, 32), name=canary,
                        role='password text', component=component)
    raw = []
    frame = capture_tree(Node((0, 0, 300, 166), password,
                              Node((30, 60, 210, 32), name='Overlapping button')),
                         # Exercise metadata journaling as well as successful rows.
                         Node((0, 0, 309, 166), name=canary), helper_output=raw)
    assert accesses == []
    assert canary not in ''.join(raw)
    assert canary not in repr(frame)
    assert canary not in journal_stream.getvalue()
    assert 'size_mismatch' in journal_stream.getvalue()
    tombstones = [e for e in frame.elements if e.sensitive]
    if component:
        assert len(tombstones) == 1
        tombstone = tombstones[0]
        assert (tombstone.name, tombstone.role, tombstone.bounds) == (
            '', 'password text', (-570, 310, 210, 32))
        assert observation.ground(
            frame, observation.semantic_target(frame, 'Overlapping button')) is None
    else:
        assert tombstones == []


def test_incomplete_tree_reason_never_leaks_arbitrary_helper_text(journal_stream):
    error = observation.IncompleteTree('private secret from malformed helper output')
    assert error.reason == str(error) == 'read-error'
    assert 'private secret' not in journal_stream.getvalue()



@pytest.mark.parametrize('windows', [
    (),                                                    # no candidate
    (Node((0, 0, 309, 166), name='Private size'),),        # no candidate
    (Node((0, 0, 300, 166)), Node((0, 0, 300, 166))),      # multiple candidates
], ids=['no-window', 'size-mismatch', 'ambiguous'])
def test_hw2c_unresolved_window_refuses_the_pixel_lane(
        capture_tree, journal_stream, windows):
    """Combined review of #255: no uniquely-selected window means no element
    map, so the frame is window-unresolved and the pixel/VLM lane refuses
    instead of grounding with a vacuous overlap check."""
    frame = capture_tree(*windows)
    assert frame.elements == ()
    assert frame.incomplete == 'window-unresolved'
    _assert_refuses_everywhere(frame)
    assert 'incomplete window-unresolved' in journal_stream.getvalue()
