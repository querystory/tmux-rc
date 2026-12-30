import pytest

from openbus import relay


def test_the_users_words_go_as_they_said_them_from_the_line_named_to_the_newest():
    lines = ["how is the garden plan", "the, um,  beds are too close", "no wait",
             "that's rubbish, you", "tell the planner,", " but not before May"]
    assert relay.message(lines, "u2", ["bed  plan", "do it now"], ["Bed plan", "#4"]) == (
        'From the user (via voice): "the, um, beds are too close\nno wait\nthat\'s rubbish, you\n'
        'tell the planner, but not before May" [the assistant sees: Bed plan]')
    assert relay.message(lines[:1], "u1") == 'From the user (via voice): "how is the garden plan"'


@pytest.mark.parametrize(("lines", "said", "sees"), [
    ([], "u1", ()), (["a"], "u0", ()), (["a"], "u2", ()), (["a"], 1, ()), (["a"], None, ()),
    (["a"], ["u1"], ()), (["a"], "u1", "names"), (["a"], "u1", [1])])
def test_what_names_no_line_is_refused_in_words_for_the_model(lines, said, sees):
    with pytest.raises(relay.RelayError):
        relay.message(lines, said, sees)
