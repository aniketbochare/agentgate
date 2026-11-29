import pytest

from app.prompts import PromptLibrary, PromptNotFound


def make_library() -> PromptLibrary:
    lib = PromptLibrary()
    lib.create("acme", "greeter", "Hello {{name}}, welcome to {{product}}.", note="v1")
    return lib


def test_create_and_render_with_variables():
    lib = make_library()
    rendered = lib.render("acme", "greeter", {"name": "Sam", "product": "NimbusDesk"})
    assert rendered.text == "Hello Sam, welcome to NimbusDesk."
    assert rendered.version == 1
    assert rendered.via_experiment is False


def test_new_version_activates_and_archives_previous():
    lib = make_library()
    lib.create("acme", "greeter", "Hi {{name}} from {{product}}!", note="v2")
    rec = lib.get("acme", "greeter")
    assert rec.active_version == 2
    assert rec.versions[1].status == "archived"
    assert rec.versions[2].status == "active"
    assert lib.render("acme", "greeter", {"name": "Sam", "product": "X"}).text == "Hi Sam from X!"


def test_draft_version_not_served_until_activated():
    lib = make_library()
    lib.create("acme", "greeter", "Draft {{name}} {{product}}", activate=False)
    assert lib.get("acme", "greeter").active_version == 1
    lib.activate("acme", "greeter", 2)
    assert lib.render("acme", "greeter", {"name": "A", "product": "B"}).version == 2


def test_rollback_restores_previous_version():
    lib = make_library()
    lib.create("acme", "greeter", "Hi {{name}} from {{product}}!", note="v2")
    lib.rollback("acme", "greeter")
    rec = lib.get("acme", "greeter")
    assert rec.active_version == 1
    assert lib.render("acme", "greeter", {"name": "Sam", "product": "NimbusDesk"}).text.startswith("Hello Sam")


def test_rollback_without_history_raises():
    lib = make_library()
    with pytest.raises(PromptNotFound):
        lib.rollback("acme", "greeter")


def test_missing_variable_raises():
    lib = make_library()
    with pytest.raises(KeyError):
        lib.render("acme", "greeter", {"name": "Sam"})


def test_unknown_prompt_raises():
    lib = PromptLibrary()
    with pytest.raises(PromptNotFound):
        lib.render("acme", "nope", {})


def test_experiment_split_is_deterministic():
    lib = make_library()
    lib.create("acme", "greeter", "Experimental hello {{name}} / {{product}}", activate=False)
    lib.set_experiment("acme", "greeter", 2, 50)
    keys = [f"user-{i}" for i in range(40)]
    first = {k: lib.render("acme", "greeter", {"name": "N", "product": "P"}, bucket_key=k).version for k in keys}
    second = {k: lib.render("acme", "greeter", {"name": "N", "product": "P"}, bucket_key=k).version for k in keys}
    assert first == second  # same bucket key -> same version, every time
    assert set(first.values()) == {1, 2}  # both versions actually get traffic at 50%


def test_experiment_extremes():
    lib = make_library()
    lib.create("acme", "greeter", "Experimental {{name}} {{product}}", activate=False)
    lib.set_experiment("acme", "greeter", 2, 100)
    assert lib.render("acme", "greeter", {"name": "N", "product": "P"}, bucket_key="anyone").version == 2
    lib.set_experiment("acme", "greeter", 2, 0)
    assert lib.render("acme", "greeter", {"name": "N", "product": "P"}, bucket_key="anyone").version == 1


def test_tenants_are_isolated():
    lib = make_library()
    lib.create("globex", "greeter", "Globex hello {{name}} {{product}}")
    assert lib.render("globex", "greeter", {"name": "S", "product": "P"}).text.startswith("Globex")
    assert lib.render("acme", "greeter", {"name": "S", "product": "P"}).text.startswith("Hello")
