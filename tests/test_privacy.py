"""One user can't see another user's messages.

The two users import different backups, so anything that leaks can be told apart. Ada is in both, so
sharing a contact must not mix their conversations. test_shared_backup.py covers importing the same one.
"""

import pytest

from tests.support import ADA, BEN, DANA, get_json

pytestmark = pytest.mark.usefixtures("admin_backup", "regular_user_backup")


def _addresses(client):
    return {contact["normalized_address"] for contact in get_json(client, "/api/contacts")}


def test_contacts_and_totals_are_separate(admin, regular_user):
    assert _addresses(regular_user) == {ADA, DANA}
    assert {ADA, BEN} <= _addresses(admin)
    assert DANA not in _addresses(admin)

    stats = get_json(regular_user, "/api/stats")
    assert (stats["total_sms"], stats["total_mms"], stats["total_calls"]) == (2, 1, 1)


def test_a_shared_contact_has_a_separate_conversation_for_each_user(admin, regular_user):
    admins = [message["body"] for message in get_json(admin, f"/api/conversations/{ADA}")]
    regulars = [message["body"] for message in get_json(regular_user, f"/api/conversations/{ADA}")]

    assert regulars == ["Please keep the party secret"]
    assert len(admins) == 6
    assert "Please keep the party secret" not in admins


@pytest.mark.parametrize(
    ("path", "private"),
    [
        (f"/api/conversations/{BEN}", "Fish & chips"),
        (f"/api/export/csv/{BEN}", "Fish & chips"),
        (f"/api/export/json/{BEN}", "Fish & chips"),
        (f"/api/calls/{BEN}", "Ben Sample"),
        ("/api/search/global?q=chips", "Fish & chips"),
        ("/api/contacts?search=Ben", "Ben Sample"),
    ],
)
def test_a_regular_user_cannot_read_the_admins_data(admin, regular_user, path, private):
    assert private in admin.get(path).text
    response = regular_user.get(path)
    assert response.is_success
    assert "Ben" not in response.text and private not in response.text


@pytest.mark.parametrize(
    ("path", "private"),
    [
        (f"/api/conversations/{DANA}", "surprise party"),
        (f"/api/export/csv/{DANA}", "surprise party"),
        (f"/api/export/json/{DANA}", "surprise party"),
        (f"/api/calls/{DANA}", "Dana Different"),
        ("/api/search/global?q=party", "surprise party"),
        ("/api/contacts?search=Dana", "Dana Different"),
    ],
)
def test_an_admin_cannot_read_a_regular_users_data(admin, regular_user, path, private):
    assert private in regular_user.get(path).text
    response = admin.get(path)
    assert response.is_success
    assert "Dana" not in response.text and private not in response.text


def test_attachments_open_only_for_their_owner(admin, regular_user):
    (message,) = get_json(regular_user, "/api/search/global", q="cake")
    (image,) = message["media_parts"]
    attachment = f"/api/mms/{message['id']}/media/{image['id']}"

    assert regular_user.get(attachment).status_code == 200
    assert admin.get(attachment).status_code == 404

    assert regular_user.get(f"/api/export/media/{DANA}").status_code == 200
    assert admin.get(f"/api/export/media/{DANA}").status_code == 404
