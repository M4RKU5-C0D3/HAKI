from __future__ import annotations

import re
from datetime import datetime, date
from html.parser import HTMLParser
from typing import Any

from aiohttp import ClientSession

# Koha 25.11 serves a signed CSRF token in a meta tag on every OPAC page.
# Form posts (login, renew) are rejected with HTTP 403 without it.
_CSRF_META_RE = re.compile(r'<meta name="csrf-token" content="([^"]+)"')
_BORROWERNUMBER_RE = re.compile(r'name="borrowernumber" value="(\d+)"')


class KohaAuthError(Exception):
    pass


class KohaParseError(Exception):
    pass


class KohaRenewError(Exception):
    pass


class Checkout:
    __slots__ = (
        "title",
        "author",
        "due_date",
        "barcode",
        "renewals_used",
        "renewals_max",
        "item_id",
    )

    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)
        for s in self.__slots__:
            if not hasattr(self, s):
                setattr(self, s, None)

    @property
    def is_overdue(self) -> bool:
        if self.due_date is None:
            return False
        due = self.due_date.date() if isinstance(self.due_date, datetime) else self.due_date
        return due < date.today()

    @property
    def is_due_today(self) -> bool:
        if self.due_date is None:
            return False
        due = self.due_date.date() if isinstance(self.due_date, datetime) else self.due_date
        return due == date.today()


class CheckoutTableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.checkouts: list[dict[str, Any]] = []
        self._in_table = False
        self._in_row = False
        self._in_td = False
        self._td_class = ""
        self._td_text = ""
        self._current: dict[str, Any] = {}
        self._title_span = False
        self._in_label = False
        self._td_data_order = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table" and a.get("id") == "checkoutst":
            self._in_table = True
        if not self._in_table:
            return
        if tag == "tr":
            self._in_row = True
            self._current = {}
        if tag == "td" and self._in_row:
            self._in_td = True
            self._td_class = a.get("class", "")
            self._td_data_order = a.get("data-order", "")
            self._td_text = ""
        if tag == "span" and self._in_td:
            span_class = a.get("class", "")
            if "biblio-title" in span_class:
                self._title_span = True
            elif span_class == "tdlabel":
                self._in_label = True
        if tag == "a" and self._in_td and "renew" in self._td_class:
            href = a.get("href", "")
            m = re.search(r'[?&]item=(\d+)', href)
            if m:
                self._current["item_id"] = int(m.group(1))
            issue = a.get("data-issue")
            if issue and issue.isdigit():
                self._current["item_id"] = int(issue)
        if tag == "input" and self._in_td and "renew" in self._td_class:
            issue = a.get("value")
            if a.get("name") == "issue" and issue and issue.isdigit():
                self._current["item_id"] = int(issue)

    def handle_endtag(self, tag):
        if not self._in_table:
            return
        if tag == "table":
            self._in_table = False
            return
        if tag == "tr" and self._in_row:
            self._in_row = False
            if self._current.get("title") or self._current.get("barcode"):
                self.checkouts.append(self._current)
            self._current = {}
            return
        if tag == "td" and self._in_td:
            self._in_td = False
            text = self._td_text.strip()
            cls = self._td_class
            if "title" in cls:
                self._current["title"] = text
            elif "author" in cls:
                self._current["author"] = text
            elif "date_due" in cls:
                raw = self._td_data_order
                if raw:
                    try:
                        self._current["due_date"] = datetime.strptime(raw[:10], "%Y-%m-%d").date()
                    except ValueError:
                        self._current["due_date"] = text
                else:
                    self._current["due_date"] = text
            elif "barcode" in cls:
                self._current["barcode"] = text
            elif "renew" in cls:
                m = re.search(r"(\d+)\s*v[oö]n\s*(\d+)", text, re.IGNORECASE)
                if m:
                    total = int(m.group(2))
                    remaining = int(m.group(1))
                    self._current["renewals_max"] = total
                    self._current["renewals_used"] = total - remaining
            self._td_text = ""
            self._td_class = ""
            self._td_data_order = ""
            return
        if tag == "span" and self._title_span:
            self._title_span = False
        if tag == "span" and self._in_label:
            self._in_label = False

    def handle_data(self, data):
        if self._title_span:
            self._td_text += data
        elif self._in_td and "title" not in self._td_class and not self._in_label:
            self._td_text += data


class KohaClient:
    def __init__(self, session: ClientSession, url: str, userid: str, password: str):
        self._session = session
        self._url = url.rstrip("/")
        self._userid = userid
        self._password = password

    async def login(self) -> None:
        login_url = f"{self._url}/cgi-bin/koha/opac-user.pl"
        resp = await self._session.get(login_url, allow_redirects=True)
        if resp.status != 200:
            raise KohaAuthError(f"Login page returned HTTP {resp.status}")
        html = await resp.text()

        data = {"koha_login_context": "opac"}
        if 'name="login_op"' in html:
            data["login_op"] = "cud-login"
        if 'name="login_userid"' in html:
            # Koha >= 25.11 renamed the login form fields
            data["login_userid"] = self._userid
            data["login_password"] = self._password
        else:
            data["userid"] = self._userid
            data["password"] = self._password
        token = _CSRF_META_RE.search(html)
        if token:
            data["csrf_token"] = token.group(1)

        resp = await self._session.post(login_url, data=data, allow_redirects=True)
        if resp.status != 200:
            raise KohaAuthError(f"Login returned HTTP {resp.status}")
        html = await resp.text()
        if 'id="userdetails"' not in html:
            raise KohaAuthError("Login did not reach the OPAC account page")

    async def _fetch_account_page(self) -> str:
        resp = await self._session.get(
            f"{self._url}/cgi-bin/koha/opac-user.pl",
            allow_redirects=True,
        )
        if resp.status != 200:
            raise KohaParseError(f"OPAC page returned HTTP {resp.status}")
        return await resp.text()

    async def get_checkouts(self) -> list[Checkout]:
        html = await self._fetch_account_page()
        parser = CheckoutTableParser()
        parser.feed(html)
        return [Checkout(**c) for c in parser.checkouts]

    async def renew_checkout(self, item_id: int | None) -> Checkout:
        """Renew a single checkout via the OPAC and return its updated state."""
        if item_id is None:
            raise KohaRenewError("Checkout has no item id")
        await self.login()
        html = await self._fetch_account_page()

        token = _CSRF_META_RE.search(html)
        if not token:
            raise KohaRenewError("No CSRF token found on OPAC account page")
        data = {
            "csrf_token": token.group(1),
            "op": "cud-renew",
            "from": "opac_user",
            "issue": str(item_id),
        }
        borrowernumber = _BORROWERNUMBER_RE.search(html)
        if borrowernumber:
            data["borrowernumber"] = borrowernumber.group(1)

        resp = await self._session.post(
            f"{self._url}/cgi-bin/koha/opac-renew.pl",
            data=data,
            allow_redirects=True,
        )
        if resp.status != 200:
            raise KohaRenewError(f"opac-renew.pl returned HTTP {resp.status}")

        parser = CheckoutTableParser()
        parser.feed(await resp.text())
        for checkout in (Checkout(**c) for c in parser.checkouts):
            if checkout.item_id == item_id:
                return checkout
        raise KohaRenewError(
            f"Item {item_id} is no longer listed after renewal (renewal rejected or loan ended)"
        )
