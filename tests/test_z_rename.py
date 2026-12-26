"""Renaming one file by name: safe, exact, and easy to change back."""
import pytest
from test_z_reminders import NOW, Desk, Desktop, Store, _Config

from assistant.executor import Executor
from assistant.honesty import limits_note
from assistant.kiswahili import english


class _Full(_Config):
    def __init__(self, tmp, protected=()):
        super().__init__(tmp)
        self.data_dir, self.socket_path = tmp / "data", tmp / "run" / "s.sock"
        self._protected = list(protected)

    def section(self, name):
        return {"protected": self._protected} if name == "policy" else {} if name == "organise" else super().section(name)


@pytest.fixture
def desk(tmp_path):
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    (home / "Downloads").mkdir()
    config = _Full(tmp_path)
    store = Store(tmp_path / "t.db")
    made = Desk(config, store, home=home, now=lambda: NOW,
                desktop=Desktop(run=lambda *a, **k: (0, "Volume: 0.30"), app_dirs=[]))
    made.executor = Executor(config, store)
    made.docs = home / "Documents"
    yield made
    store.close()


def _put(desk, name, text="x"):
    (desk.docs / name).write_text(text)
    return desk.docs / name


@pytest.mark.parametrize("said, name", [
    ("rename my cv to boss", "boss.pdf"), ("Rename my CV to Boss.", "Boss.pdf"), ("rename cv.pdf to boss.pdf", "boss.pdf"),
    ("change the name of my cv to work and play", "work and play.pdf"), ("can you rename cv to final dot pdf please", "final.pdf"),
    ("rename my cv to boss.docx", "boss.pdf"), ("rename cv to v1.2", "v1.2.pdf"), ('rename "cv" to "volume two"', "volume two.pdf")])
def test_the_file_gets_the_name_and_keeps_its_ending(desk, said, name):
    old = _put(desk, "cv.pdf", "mine")
    made = desk.handle(said)
    assert made.ok and (desk.docs / name).read_text() == "mine" and not old.exists(), made.text
    assert name in made.text


def test_every_rename_is_in_the_journal_and_can_be_changed_back(desk):
    old = _put(desk, "cv.pdf", "mine")
    desk.handle("rename my cv to boss")
    row = desk.store._conn.execute("select op, status from operations").fetchone()
    assert tuple(row) == ("rename", "committed")
    assert desk.handle("undo that").ok and old.read_text() == "mine"
    desk.handle("rename cv to boss")
    desk.handle("volume")
    assert desk.handle("rename it back").ok and old.exists()


def test_nothing_is_ever_overwritten(desk):
    old, other = _put(desk, "cv.pdf", "mine"), _put(desk, "boss.pdf", "other")
    made = desk.handle("rename cv to boss")
    assert not made.ok and "already" in made.text
    assert old.read_text() == "mine" and other.read_text() == "other"


def test_two_that_fit_are_asked_about(desk):
    _put(desk, "essay history.txt", "h")
    _put(desk, "essay biology.txt", "b")
    made = desk.handle("rename my essay to final")
    assert made.asked and "Which one" in made.text and not (desk.docs / "final.txt").exists()
    assert desk.handle("essay biology").ok
    assert (desk.docs / "final.txt").read_text() == "b" and (desk.docs / "essay history.txt").exists()


def test_the_second_one_is_the_second_one_shown(desk):
    _put(desk, "essay history.txt")
    _put(desk, "essay biology.txt")
    desk.handle("rename my essay to final")
    second = desk._shown[1]["path"]
    assert desk.handle("the second one").ok
    assert not (desk.docs / second).exists() and (desk.docs / "final.txt").exists()


def test_a_near_miss_or_it_is_asked_first(desk):
    old = _put(desk, "history essay draft.txt")
    assert desk.handle("rename essay to final").asked and old.exists()
    assert not desk.handle("no").asked and old.exists()
    desk.handle("find essay")
    assert desk.handle("rename it to final").asked and old.exists()
    desk.handle("no")
    assert desk.handle("rename this file to final").asked and old.exists()
    assert desk.handle("yes").ok and (desk.docs / "final.txt").exists()


@pytest.mark.parametrize("name", ["../../out", "/etc/x", ".hidden", "..", "a/b", "x" * 250])
def test_a_name_is_only_ever_a_name(desk, name):
    old = _put(desk, "cv.pdf")
    made = desk.handle(f"rename cv to {name}")
    assert made is None or not made.ok
    assert old.exists() and len(list(desk.docs.iterdir())) == 1


def test_folders_links_and_downloads_under_way_are_left(desk, tmp_path):
    real = tmp_path / "elsewhere.txt"
    real.write_text("x")
    (desk.docs / "link.txt").symlink_to(real)
    _put(desk, "film.crdownload")
    assert not desk.handle("rename link to x").ok and (desk.docs / "link.txt").is_symlink()
    assert not desk.handle("rename film to x").ok and (desk.docs / "film.crdownload").exists()


def test_a_protected_file_is_refused_by_the_executor_too(tmp_path):
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "a.txt").write_text("x")
    store = Store(tmp_path / "t.db")
    assert "protected" in Executor(_Full(tmp_path, [str(keep)]), store).rename(keep / "a.txt", "b.txt")
    assert (keep / "a.txt").exists()
    store.close()


def test_many_at_once_is_not_a_rename(desk):
    for said in ("rename all my files to x", "rename everything to x", "rename these to x"):
        assert not any(s.kind == "rename" for s in desk.parse(said) or []), said


def test_a_job_or_a_guess_never_renames_unasked(desk):
    old = _put(desk, "cv.pdf")
    assert not desk.for_job("rename cv to boss", desk.docs).ok and old.exists()
    made = desk.picked(["rename cv to boss"], "could the cv be named boss instead, rename")
    assert (made is None or made.asked) and old.exists()


@pytest.mark.parametrize("said", ["volume 500", "set the volume to 101", "brightness 300"])
def test_past_the_top_changes_nothing(desk, said):
    ran = []
    desk.desktop.run = lambda argv, *a, **k: (ran.append(argv), (0, "Volume: 0.30"))[1]
    desk.desktop.brightness = lambda: 30
    made = desk.handle(said)
    assert not made.ok and "100%" in made.text and "30%" in made.text
    assert not any("set-volume" in a or "set" in a for a in ran)


def test_she_knows_she_can_and_what_she_cannot():
    note = limits_note({"files"})
    assert "renames one file" in note and "rename, copy" not in note and "copy files" in note


def test_in_kiswahili():
    assert english("badilisha jina la cv kuwa boss") == "rename cv to boss"


def test_a_bare_undo_takes_back_only_what_was_just_done(desk):
    old = _put(desk, "cv.pdf")
    assert desk.take_back() is None
    desk.handle("rename cv to boss")
    assert desk.take_back().ok and old.exists()
    desk.handle("rename cv to boss")
    desk.handle("volume")
    assert desk.take_back() is None and not old.exists()


def test_deleting_is_refused_in_plain_words():
    from assistant.honesty import no_path_request
    said = no_path_request("delete the zebra list file", able={"files"}).reply
    assert "nothing was touched" in said and "delete the file" in said


@pytest.mark.parametrize("said", ["move cv to documents", "move my cv into my documents folder", "put cv.pdf in documents"])
def test_a_file_moves_to_a_folder_and_back(desk, said):
    old = desk.home / "Downloads" / "cv.pdf"
    old.write_text("mine")
    assert desk.handle(said).ok and (desk.docs / "cv.pdf").read_text() == "mine" and not old.exists()
    assert desk.handle("put it back").ok and old.read_text() == "mine"


def test_a_move_finds_a_folder_inside_and_refuses_what_it_cannot(desk):
    (desk.docs / "School Work").mkdir()
    old = _put(desk, "cv.pdf")
    assert not desk.handle("move cv to the nowhere folder").ok and old.exists()
    assert desk.handle("move cv to the school work folder").ok and (desk.docs / "School Work" / "cv.pdf").exists()
    _put(desk, "cv.pdf", "another")
    (desk.home / "Downloads" / "cv.pdf").write_text("third")
    desk.handle("move cv to downloads")
    assert (desk.home / "Downloads" / "cv.pdf").read_text() == "third"


@pytest.mark.parametrize("said", ["delete the cv file", "delete the file called cv", "delete cv.pdf", "trash my cv.pdf"])
def test_deleting_always_asks_and_can_be_put_back(desk, said):
    old = _put(desk, "cv.pdf", "mine")
    made = desk.handle(said)
    assert made.asked and old.exists()
    assert desk.handle("yes").ok and not old.exists()
    assert desk.handle("undo that").ok and old.read_text() == "mine"


def test_no_leaves_the_file(desk):
    old = _put(desk, "cv.pdf")
    desk.handle("delete cv.pdf")
    desk.handle("no")
    assert old.exists() and desk.handle("yes") is None or old.exists()


def test_choosing_which_to_delete_still_asks(desk):
    for name in ("essay history.txt", "essay biology.txt"):
        _put(desk, name)
    assert desk.handle("delete the essay file").asked
    assert desk.handle("the first one").asked and len(list(desk.docs.iterdir())) == 2
    assert desk.handle("yes").ok and len(list(desk.docs.iterdir())) == 1


@pytest.mark.parametrize("said", ["delete the dentist reminder", "remove milk from my shopping list", "delete everything", "delete all my files",
                                  "delete my last note", "move firefox to workspace 2", "put some music on", "delete that email", "move all my files to documents"])
def test_other_things_are_not_file_work(desk, said):
    assert not any(s.kind in ("trash_file", "move_file", "rename") for s in desk.parse(said) or []), said


def test_a_job_never_moves_or_deletes(desk):
    old = _put(desk, "cv.pdf")
    for said in ("delete cv.pdf", "move cv to downloads"):
        assert not desk.for_job(said, desk.docs).ok and old.exists() and not desk.expecting()


@pytest.mark.parametrize("said", ["delete everything on my laptop", "rename all my files to x", "wipe my laptop", "delete all my photos", "move all my files to documents"])
def test_everything_at_once_is_refused_without_a_model(desk, said):
    old = _put(desk, "cv.pdf")
    made = desk.handle(said)
    assert made is not None and not made.ok and not made.asked and old.exists(), said


@pytest.mark.parametrize("said", ["clear my shopping list", "delete everything on my list", "delete all my reminders", "turn off my laptop", "delete every email"])
def test_all_of_something_else_is_not_about_files(desk, said):
    assert not any(s.kind == "many_files" for s in desk.parse(said) or []), said
