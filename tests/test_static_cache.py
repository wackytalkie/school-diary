"""After a release the browser must not keep using an old stylesheet (owner, 2026-12-07: the Members subject
editor showed unstyled because the browser kept the previous admin9.css)."""


def test_static_files_are_revalidated_on_every_page(client):
    response = client.get("/static/admin9.css")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-cache"
    etag = response.headers["etag"]
    again = client.get("/static/admin9.css", headers={"if-none-match": etag})
    assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"
