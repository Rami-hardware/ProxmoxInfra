#!/usr/bin/env python3
"""Apply a Homarr board definition through Homarr's API (dashboard as code).

The definition is templates/homarr-board.yml.j2, rendered to JSON by
tasks/homarr.yml. Usage: homarr_board.py <board.json>, with HOMARR_URL and
HOMARR_API_KEY in the environment. Stdlib only.

Idempotent: apps are upserted by name, the board's sections and items are
saved only when they differ from git (edits made in the UI are reverted),
and settings / home-board changes are made only when needed. Prints one JSON
line: {"changed": bool, "actions": [...]}.

Integrations (data sources for widgets) are created by name; their secret
values come from environment variables named in the definition ({"env":
"VAR"}), so no secret is written to the definition file. An existing
integration's secrets are never re-sent (they can't be read back to compare):
to rotate one, delete the integration in Homarr and let the next run
recreate it.

Layouts: a board has one layout per screen size, each with a column count
and a breakpoint (the minimum window width it applies from; Homarr uses the
largest breakpoint that fits). They are matched by name. Sections and items
give a position per layout in "at": {"<layout name>": {x, y, w, h}}; an item
with no position for a layout is not shown there. A plain x/y/w/h applies to
the first layout only. Homarr's save only updates the positions an existing
item already has (and a new layout copies every item into it), so an item
whose set of layouts changes is recreated: saved once without it, then with
it. A container (box) section must be placed in every layout.

Written for Homarr v2: boxes are "container" sections (v1 called them
"dynamic"; v2 still accepts that and converts it).

Section and item IDs are derived from the board name and the keys in the
definition, so they stay stable across runs. Apps that are not in the
definition are left alone (they may be used by other boards).
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

URL = os.environ["HOMARR_URL"].rstrip("/")
KEY = os.environ["HOMARR_API_KEY"]
ADVANCED_DEFAULTS = {"title": None, "customCssClasses": [], "borderColor": ""}
# Homarr v2 container (box) options; it fills in any missing key with these,
# so they're sent in full to compare equal with what it stores.
CONTAINER_DEFAULTS = {
    "title": "", "customCssClasses": [], "borderColor": "", "showLabel": True,
    "collapsible": False, "showOpenAll": False, "scrollable": False,
    "autoExpand": {"enabled": False, "itemId": None, "inactiveDisplay": "collapsed",
                   "fitToContent": False},
}
BOX_KINDS = ("container", "dynamic")
actions = []


class ApiError(Exception):
    pass


def call(method, path, body=None, fatal=True):
    req = urllib.request.Request(
        URL + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"ApiKey": KEY, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as err:
        msg = f"{method} {path} -> HTTP {err.code}: {err.read().decode()[:2000]}"
        if fatal:
            sys.exit(msg)
        raise ApiError(msg) from None
    return json.loads(raw) if raw else None


def trpc_query(proc, data):
    query = urllib.parse.quote(json.dumps({"json": data}))
    return call("GET", f"/api/trpc/{proc}?input={query}")["result"]["data"]["json"]


def trpc_mutate(proc, data, fatal=True):
    return call("POST", f"/api/trpc/{proc}", {"json": data}, fatal=fatal)


# Homarr major version, from /api/info. The definition is written for v2; for
# v1 (still running on staging until main moves the chart) boxes go out as
# "dynamic" and app tiles as openInNewTab.
MAJOR = 2


def wait_ready():
    global MAJOR
    for _ in range(30):
        try:
            req = urllib.request.Request(URL + "/api/info", headers={"ApiKey": KEY})
            with urllib.request.urlopen(req, timeout=5) as resp:
                version = str(json.loads(resp.read() or b"{}").get("version", "2"))
                MAJOR = int(version.lstrip("v").split(".")[0] or 2)
                return
        except urllib.error.HTTPError as err:
            if err.code in (401, 403):
                sys.exit(f"Homarr rejected the API key (HTTP {err.code}): it was deleted or is wrong. "
                         "Create a new one in Homarr (Tools -> API) and update the repo secret "
                         "VAULT_HOMARR_API_KEY.")
            time.sleep(5)
        except (urllib.error.URLError, OSError):
            time.sleep(5)
    sys.exit(f"Homarr at {URL} did not answer /api/info within 150 s")


def upsert_apps(apps):
    existing = {a["name"]: a for a in call("GET", "/api/apps")}
    ids = {}
    for app in apps:
        want = {
            "name": app["name"],
            "description": app.get("description"),
            "iconUrl": app["iconUrl"],
            "href": app["href"],
            "pingUrl": app.get("pingUrl"),
        }
        cur = existing.get(app["name"])
        if cur is None:
            created = call("POST", "/api/apps", want)
            ids[app["name"]] = created.get("appId") or created["id"]
            actions.append(f"app created: {app['name']}")
        else:
            ids[app["name"]] = cur["id"]
            if any(cur.get(k) != v for k, v in want.items()):
                call("PATCH", f"/api/apps/{cur['id']}", want)
                actions.append(f"app updated: {app['name']}")
    return ids


def upsert_integrations(integrations, app_ids):
    """Returns name -> id. An integration that can't be created (e.g. Homarr
    can't reach the service yet) is skipped with a warning, and so are the
    items that use it: the rest of the board still applies, and the next run
    retries.

    Each integration is linked to the app of the same name (or "app" in the
    definition). Widgets link to the integration's external URL, which is the
    app's href when none is set; unlinked, they would send the browser to the
    in-cluster url (seerr.media.svc.cluster.local)."""
    existing = {i["name"]: i for i in trpc_query("integration.all", {})}
    ids = {}
    for spec in integrations:
        cur = existing.get(spec["name"])
        want_app = app_ids.get(spec.get("app", spec["name"]))
        if cur is None:
            secrets = []
            for sec in spec.get("secrets", []):
                value = os.environ.get(sec["env"], "") if "env" in sec else sec["value"]
                if not value:
                    sys.exit(f"integration {spec['name']}: secret {sec['kind']} is empty")
                secrets.append({"kind": sec["kind"], "value": value})
            create = {"name": spec["name"], "kind": spec["kind"], "url": spec["url"],
                      "secrets": secrets, "attemptSearchEngineCreation": False}
            if want_app:
                create["app"] = {"id": want_app}
            try:
                res = trpc_mutate("integration.create", create, fatal=False)
            except ApiError as err:
                actions.append(f"warning: integration {spec['name']} not created: {str(err)[:300]}")
                continue
            data = (res or {}).get("result", {}).get("data", {}).get("json") or {}
            if isinstance(data, dict) and data.get("error"):
                actions.append(f"warning: integration {spec['name']} not created, connection test "
                               f"failed: {json.dumps(data['error'])[:300]}")
                continue
            cur = {i["name"]: i for i in trpc_query("integration.all", {})}[spec["name"]]
            actions.append(f"integration created: {spec['name']}")
        else:
            # integration.all has no app link; byId does. update needs appId
            # (null unlinks); value None keeps a stored secret.
            detail = trpc_query("integration.byId", {"id": cur["id"]})
            cur_app = (detail.get("app") or {}).get("id")
            if cur.get("url") != spec["url"] or cur_app != want_app:
                trpc_mutate("integration.update", {
                    "id": cur["id"], "name": spec["name"], "url": spec["url"], "appId": want_app,
                    "externalUrl": detail.get("externalUrl"),
                    "secrets": [{"kind": sec["kind"], "value": None} for sec in spec.get("secrets", [])]})
                actions.append(f"integration updated: {spec['name']}")
        ids[spec["name"]] = cur["id"]
    return ids


def get_board(name):
    if not any(b["name"] == name for b in call("GET", "/api/boards")):
        return None
    return trpc_query("board.getBoardByName", {"name": name})


def spec_layouts(spec):
    """[{name, columns, breakpoint}], first = the one plain x/y/w/h belong to."""
    return spec.get("layouts") or [{"name": "Base", "columns": spec["columns"], "breakpoint": 0}]


def ensure_board(spec):
    name = spec["name"]
    wanted = spec_layouts(spec)
    board = get_board(name)
    if board is None:
        call("POST", "/api/boards",
             {"name": name, "columnCount": wanted[0]["columns"], "isPublic": spec["public"]})
        actions.append(f"board created: {name}")
        board = get_board(name)
    if board["isPublic"] != spec["public"]:
        call("PATCH", f"/api/boards/{board['id']}/visibility",
             {"visibility": "public" if spec["public"] else "private"})
        actions.append(f"board visibility: {'public' if spec['public'] else 'private'}")

    current = {(lay["name"], lay["columnCount"], lay["breakpoint"]) for lay in board["layouts"]}
    if current != {(lay["name"], lay["columns"], lay["breakpoint"]) for lay in wanted}:
        by_name = {lay["name"]: lay["id"] for lay in board["layouts"]}
        # Unknown ids are created (Homarr copies item positions over from the
        # closest layout; saveBoard below then sets the real ones); existing
        # layouts not listed are deleted.
        trpc_mutate("board.saveLayouts", {"id": board["id"], "layouts": [
            {"id": by_name.get(lay["name"], f"new-{lay['name']}"), "name": lay["name"],
             "columnCount": lay["columns"], "breakpoint": lay["breakpoint"]} for lay in wanted]})
        actions.append("board layouts: " + ", ".join(
            f"{lay['name']} {lay['columns']} cols from {lay['breakpoint']}px" for lay in wanted))
        board = get_board(name)  # a column change gives a layout a new id
    return board


def stable_id(board_name, kind, key):
    return f"{board_name}-{kind}-{key}"[:64]


def positions(obj, layout_ids, default_layout, every_layout=False):
    """[(layout_id, {x, y, w, h})] for every layout the object is placed in."""
    at = obj.get("at") or {default_layout: {k: obj[k] for k in ("x", "y", "w", "h")}}
    unknown = set(at) - set(layout_ids)
    if unknown:
        sys.exit(f"{obj['key']}: position for unknown layout(s) {sorted(unknown)}")
    if every_layout and set(at) != set(layout_ids):
        sys.exit(f"{obj['key']}: a box needs a position in every layout {sorted(layout_ids)}")
    return [(layout_ids[name], pos) for name, pos in at.items()]


def desired_sections(board_name, sections, layout_ids, default_layout):
    """empty/category sections stack vertically (y); a container section is a
    titled box placed inside another section's grid (parent, x, y, w, h)."""
    out = []
    for sec in sections:
        sid = stable_id(board_name, "s", sec["key"])
        if sec["kind"] in BOX_KINDS:
            options = dict(CONTAINER_DEFAULTS, title=sec.get("title", ""),
                           borderColor=sec.get("borderColor", ""))
            box = {"id": sid, "kind": "container", "collapsed": False, "options": options}
            if MAJOR < 2:  # v1 "dynamic" knows only these options and no collapsed
                box = {"id": sid, "kind": "dynamic", "options": {
                    k: options[k] for k in ("title", "customCssClasses", "borderColor")}}
            out.append(dict(box, **{
                "layouts": [{
                    "layoutId": layout_id,
                    "parentSectionId": stable_id(board_name, "s", sec["parent"]),
                    "xOffset": pos["x"], "yOffset": pos["y"],
                    "width": pos["w"], "height": pos["h"],
                } for layout_id, pos in positions(sec, layout_ids, default_layout, every_layout=True)],
            }))
            continue
        item = {"id": sid, "kind": sec["kind"], "yOffset": sec["y"], "xOffset": 0}
        if sec["kind"] == "category":
            item.update(name=sec["name"], collapsed=sec.get("collapsed", False))
        out.append(item)
    return out


def desired_items(board_name, items, layout_ids, default_layout, app_ids, integration_ids):
    out = []
    for it in items:
        wanted = it.get("integrations", [])
        missing = [name for name in wanted if name not in integration_ids]
        # integrationsAny: keep the item with the integrations that exist
        # (e.g. a calendar fed by Sonarr and Radarr); left out only if none do.
        if missing and not (it.get("integrationsAny") and len(missing) < len(wanted)):
            actions.append(f"warning: item {it['key']} left out, integration missing: {', '.join(missing)}")
            continue
        if missing:
            actions.append(f"warning: item {it['key']} without integration: {', '.join(missing)}")
        options = dict(it.get("options", {}))
        if MAJOR < 2 and "openIn" in options:
            options["openInNewTab"] = options.pop("openIn") == "newTab"
        if "app" in it:
            options["appId"] = app_ids[it["app"]]
        if "apps" in it:
            options["items"] = [app_ids[name] for name in it["apps"]]
        out.append({
            "id": stable_id(board_name, "i", it["key"]),
            "kind": it["kind"],
            "options": options,
            "integrationIds": [integration_ids[name] for name in wanted if name in integration_ids],
            "advancedOptions": dict(ADVANCED_DEFAULTS, **it.get("advanced", {})),
            "layouts": [{
                "layoutId": layout_id,
                "sectionId": stable_id(board_name, "s", it["section"]),
                "xOffset": pos["x"], "yOffset": pos["y"],
                "width": pos["w"], "height": pos["h"],
            } for layout_id, pos in positions(it, layout_ids, default_layout)],
        })
    return out


def normalize(sections, items):
    """Comparable form of a board's content (key order and extra fields ignored)."""
    def norm_section(sec):
        if sec["kind"] in BOX_KINDS:
            return {"id": sec["id"], "kind": "container", "options": sec.get("options", {}),
                    "collapsed": bool(sec.get("collapsed")) if MAJOR >= 2 else None,
                    "layouts": sorted(
                        ({k: lay[k] for k in ("layoutId", "parentSectionId", "xOffset", "yOffset",
                                              "width", "height")} for lay in sec.get("layouts", [])),
                        key=lambda lay: lay["layoutId"])}
        # v2 adds name (tab title) to empty sections; null = no name.
        return {k: sec.get(k) for k in ("id", "kind", "yOffset", "xOffset", "name", "collapsed")
                if sec.get(k) is not None or (sec["kind"] == "category" and k in sec)}

    sec = sorted(json.dumps(norm_section(s), sort_keys=True) for s in sections)
    itm = sorted(
        json.dumps({
            "id": i["id"], "kind": i["kind"], "options": i["options"],
            "integrationIds": sorted(i.get("integrationIds", [])),
            "advancedOptions": i.get("advancedOptions", {}),
            "layouts": sorted(
                ({k: lay[k] for k in ("layoutId", "sectionId", "xOffset", "yOffset", "width", "height")}
                 for lay in i["layouts"]), key=lambda lay: lay["layoutId"]),
        }, sort_keys=True)
        for i in items)
    return sec, itm


def main():
    spec = json.load(open(sys.argv[1]))
    wait_ready()
    app_ids = upsert_apps(spec["apps"])
    integration_ids = upsert_integrations(spec.get("integrations", []), app_ids)
    board = ensure_board(spec["board"])
    name = spec["board"]["name"]
    layout_ids = {lay["name"]: lay["id"] for lay in board["layouts"]}
    default_layout = spec_layouts(spec["board"])[0]["name"]

    sections = desired_sections(name, spec["sections"], layout_ids, default_layout)
    items = desired_items(name, spec["items"], layout_ids, default_layout, app_ids, integration_ids)
    if normalize(sections, items) != normalize(board["sections"], board["items"]):
        def layout_set(obj):
            return {lay["layoutId"] for lay in obj["layouts"]}
        live = {i["id"]: i for i in board["items"]}
        stale = {i["id"] for i in items if i["id"] in live and layout_set(live[i["id"]]) != layout_set(i)}
        if stale:
            trpc_mutate("board.saveBoard", {"id": board["id"], "sections": sections,
                                            "items": [i for i in items if i["id"] not in stale]})
            actions.append("recreated (layouts changed): " + ", ".join(sorted(s[len(name) + 3:] for s in stale)))
        trpc_mutate("board.saveBoard", {"id": board["id"], "sections": sections, "items": items})
        actions.append(f"board content saved ({len(sections)} sections, {len(items)} items)")

    settings = spec.get("settings", {})
    if any(board.get(k) != v for k, v in settings.items()):
        call("PATCH", f"/api/boards/{board['id']}/settings", settings)
        actions.append("board settings updated")

    if spec["board"].get("home"):
        current = call("GET", "/api/settings/board")
        if current.get("homeBoardId") != board["id"] or current.get("mobileHomeBoardId") != board["id"]:
            call("PATCH", "/api/settings/board",
                 {"homeBoardId": board["id"], "mobileHomeBoardId": board["id"]})
            actions.append("set as global home board (desktop + mobile)")

    print(json.dumps({"changed": bool([a for a in actions if not a.startswith("warning")]),
                      "actions": actions}))


if __name__ == "__main__":
    main()
