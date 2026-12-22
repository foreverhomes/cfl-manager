"""HTTP clients for the Fantrax public API and the NHL.com stats API."""

import json
import time
from typing import Any, Dict, List, Optional

import requests

USER_AGENT = "cfl-manager/0.1 (personal fantasy league analysis)"


class _Http:
    def __init__(self, base_url: str, timeout: float = 30.0, retries: int = 3):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return self._request("GET", path, params=params)

    def post(self, path: str, params: Dict[str, Any], body: Dict[str, Any]) -> Any:
        return self._request("POST", path, params=params, json=body)

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = "{}/{}".format(self.base_url, path.lstrip("/"))
        for attempt in range(1, self.retries + 1):
            try:
                resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
                if resp.status_code >= 500 or resp.status_code == 429:
                    raise requests.HTTPError("HTTP {}".format(resp.status_code), response=resp)
                resp.raise_for_status()
                # Decode from bytes: Fantrax omits a charset, which makes requests fall back to latin-1.
                return json.loads(resp.content)
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as exc:
                retryable = not isinstance(exc, requests.HTTPError) or (
                    exc.response is not None and (exc.response.status_code >= 500 or exc.response.status_code == 429)
                )
                if attempt == self.retries or not retryable:
                    raise
                time.sleep(1.5 * attempt)


def fetch_sheet_csv(source: str) -> str:
    """CSV text of one tab of a Google Sheet (by its normal /edit URL, gid included), a direct
    CSV URL, or a local CSV file path. Google Sheets must be shared as "anyone with the link"."""
    import os
    import re

    if os.path.exists(source):
        with open(source, encoding="utf-8-sig") as f:
            return f.read()
    m = re.search(r"/spreadsheets/d/([\w-]+)", source)
    url = source
    if m and "/export" not in source:
        # Without a gid Google exports the first tab, which is what a bare sheet link means.
        gid = re.search(r"[#?&]gid=(\d+)", source)
        url = "https://docs.google.com/spreadsheets/d/{}/export?format=csv{}".format(
            m.group(1), "&gid=" + gid.group(1) if gid else "")
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
    resp.raise_for_status()
    if "text/html" in resp.headers.get("Content-Type", ""):
        raise RuntimeError("{} isn't publicly readable. Share it as 'Anyone with the link can view', "
                           "or download the tab as CSV and point salary_sheets.json at the file.".format(source))
    return resp.content.decode("utf-8-sig")


class FantraxClient:
    """Fantrax public REST API (https://www.fantrax.com/developer). Every call needs an API key."""

    def __init__(self, league_id: str, token: Optional[str]):
        self.league_id = league_id
        self.token = token
        self.http = _Http("https://www.fantrax.com/fxea/general")

    def _call(self, path: str, params: Dict[str, Any]) -> Any:
        # The key goes in the body because request errors, URL included, are saved in sync_log.
        # The rest goes in both: in a POST, Fantrax reads leagueId only from the URL and period only from the body.
        data = self.http.post(path, params, {**params, "apiKey": self.token})
        # Fantrax reports errors, a missing or invalid key included, with a 200.
        if isinstance(data, dict) and "error" in data:
            raise RuntimeError("Fantrax: {}".format(data["error"].get("message")))
        return data

    def league_info(self, exclude_player_info: bool = False) -> Dict[str, Any]:
        params: Dict[str, Any] = {"leagueId": self.league_id}
        if exclude_player_info:
            params["excludePlayerInfo"] = "true"
        return self._call("getLeagueInfo", params)

    def team_rosters(self, period: Optional[int] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {"leagueId": self.league_id}
        if period is not None:
            params["period"] = period
        return self._call("getTeamRosters", params)

    def standings(self) -> List[Dict[str, Any]]:
        return self._call("getStandings", {"leagueId": self.league_id})

    def matchup_scores(self, period: Optional[int] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {"leagueId": self.league_id}
        if period is not None:
            params["period"] = period
        return self._call("getMatchupScores", params)

    def player_ids(self, sport: str = "NHL") -> Dict[str, Dict[str, Any]]:
        return self._call("getPlayerIds", {"sport": sport})


class NHLStatsClient:
    """NHL.com stats REST API (api.nhle.com/stats/rest). Public, no auth."""

    REGULAR_SEASON = 2
    PAGE_SIZE = 100  # the API caps every response at 100 rows, whatever limit asks for

    def __init__(self):
        self.http = _Http("https://api.nhle.com/stats/rest/en")
        self.web = _Http("https://api-web.nhle.com/v1")

    def _report(self, report: str, season_id: int) -> List[Dict[str, Any]]:
        """Every row of a stats report, fetched page by page in a stable playerId order."""
        rows: List[Dict[str, Any]] = []
        while True:
            data = self.http.get(
                report,
                {
                    "limit": self.PAGE_SIZE,
                    "start": len(rows),
                    # NHL.com answers 400 without these flags, this sort form, or the season as a range.
                    "sort": '[{"property":"playerId","direction":"ASC"}]',
                    "isAggregate": "false",
                    "isGame": "false",
                    "cayenneExp": "gameTypeId={0} and seasonId<={1} and seasonId>={1}".format(
                        self.REGULAR_SEASON, season_id),
                },
            )
            page = data.get("data", [])
            rows.extend(page)
            if not page or len(rows) >= data.get("total", len(rows)):
                return rows

    def skater_stats(self, season_id: int) -> List[Dict[str, Any]]:
        """Skater summary joined with the 'realtime' report (hits, blocks)."""
        summary = self._report("skater/summary", season_id)
        realtime = {r["playerId"]: r for r in self._report("skater/realtime", season_id)}
        merged = []
        for s in summary:
            rt = realtime.get(s["playerId"], {})
            merged.append({**s, "hits": rt.get("hits"), "blockedShots": rt.get("blockedShots")})
        return merged

    def goalie_stats(self, season_id: int) -> List[Dict[str, Any]]:
        return self._report("goalie/summary", season_id)

    def bios(self, kind: str, season_id: int) -> List[Dict[str, Any]]:
        """Birth dates (and draft info) for every skater or goalie who played that season."""
        return self._report("{}/bios".format(kind), season_id)

    def search_players(self, name: str) -> List[Dict[str, Any]]:
        """NHL.com player search, which also covers prospects who haven't played an NHL game."""
        return _Http("https://search.d3.nhle.com/api/v1").get(
            "search/player", {"culture": "en-us", "limit": 10, "q": name}) or []

    def player_landing(self, nhl_id: int) -> Dict[str, Any]:
        return self.web.get("player/{}/landing".format(nhl_id))

    def schedule_week(self, day: str) -> Dict[str, Any]:
        """League schedule for the week starting at `day` (YYYY-MM-DD); includes nextStartDate."""
        return self.web.get("schedule/{}".format(day))
