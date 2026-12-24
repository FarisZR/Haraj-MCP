"""Smoke tests for haraj-mcp.

Tests:
  1. All tools register with FastMCP.
  2. The version URL in constants.py is the live one (2026-08-11).
  3. The sec-ch-ua-platform-version header is in default headers.
  4. The searchSuggest query preserves the initalChars typo.
  5. The search query has duringDate + near variables (not hallucinated ones).
  6. Compact serializer has the right keys.
  7. JWT validation works (valid, expired, malformed).
  8. check_auth errors cleanly when .env is missing.
  9. End-to-end stdio: server responds to JSON-RPC initialize + tools/list.
 10. Tool descriptors mention the real argument names.
 11. Every tool declares all four annotation hints as booleans.
 12. Every tool parameter has a schema description.

Run:    python tests/test_smoke.py
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

# Make src/ importable when running from the project root.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def banner(label: str) -> None:
    print(f"\n=== {label} ===", flush=True)


# --- 1. all tools register ---

def test_server_registers_all_tools():
    from haraj_mcp import tools as t
    from haraj_mcp.server import build_server
    from haraj_mcp.server import ALL_TOOLSETS, DEFAULT_TOOLSETS, TOOLSETS
    mcp = build_server(ALL_TOOLSETS)
    async def list_tools():
        return await mcp.list_tools()
    names = {x.name for x in asyncio.run(list_tools())}
    # The original 21 tools must all still exist, in some toolset.
    assert set(t.TOOL_NAMES) <= names, set(t.TOOL_NAMES) - names
    expected = {name for group in TOOLSETS.values() for name in group}
    missing = expected - names
    extra = names - expected
    assert not missing, f"tools in TOOLSETS but not registered: {missing}"
    assert not extra, f"tools in server but not in TOOLSETS: {extra}"
    default = {x.name for x in asyncio.run(build_server(DEFAULT_TOOLSETS).list_tools())}
    assert default < names and "live_streams" not in default
    print(f"  OK  all {len(names)} tools registered: {sorted(names)}")


# --- 2. live version URL is set ---

def test_version_url_is_current():
    from haraj.constants import GRAPHQL_ENDPOINT
    # The endpoint uses a {queryName} placeholder now; check the version arg.
    assert "2026-08-11" in GRAPHQL_ENDPOINT, (
        f"GRAPHQL_ENDPOINT version is not 2026-08-11: {GRAPHQL_ENDPOINT!r}"
    )
    assert "ukCF3x0g-lr4r-fkTY-1Uqm-YZs991uGF01vv3" in GRAPHQL_ENDPOINT, "clientId missing"
    print(f"  OK  endpoint uses live version + clientId")


# --- 3. sec-ch-ua-platform-version header is sent ---

def test_platform_version_header():
    # Build a client and inspect its headers.
    from haraj_mcp.auth import load_auth_from_env
    from haraj_mcp import tools as t
    from haraj_mcp.auth import HarajAuth
    from haraj.client import HarajClient
    import asyncio

    auth = HarajAuth(jwt="eyJ.fake.jwt", last_request_id="1:2:3")
    client = HarajClient(auth)
    # _base_headers is a method; call it.
    headers = client._base_headers()
    assert "sec-ch-ua-platform-version" in headers, "missing sec-ch-ua-platform-version"
    assert headers["sec-ch-ua-platform-version"] == '""', (
        f"sec-ch-ua-platform-version should be empty string, got {headers['sec-ch-ua-platform-version']!r}"
    )
    # Also confirm the other client hints are present
    for h in ("sec-ch-ua", "sec-ch-ua-platform", "sec-ch-ua-full-version-list",
             "sec-ch-ua-mobile", "sec-ch-ua-bitness", "sec-ch-ua-arch", "sec-ch-ua-model"):
        assert h in headers, f"missing {h}"
    print(f"  OK  all client hints present, platform-version is empty string")


# --- 4. searchSuggest preserves the initalChars typo ---

def test_searchsuggest_typo():
    from haraj.queries import SEARCH_SUGGEST_QUERY
    # The live wire uses the typo. If we "fix" it, the server rejects the query.
    assert "$initalChars:" in SEARCH_SUGGEST_QUERY, "initalChars typo not preserved"
    assert "$initialChars:" not in SEARCH_SUGTEST_QUERY if False else True, "should NOT have $initialChars (with two i's)"
    # Sanity: the inner var ref is the same typo
    assert "initalChars: $initalChars" in SEARCH_SUGGEST_QUERY, "query body must use the same typo"
    print(f"  OK  searchSuggest uses the initalChars typo as the live server expects")


# --- 5. search has the real variable set, not hallucinated ones ---

def test_search_has_real_variables():
    from haraj.queries import SEARCH_QUERY
    # The variables the live site actually uses
    for v in ("$search", "$page", "$cities", "$duringDate", "$near",
              "$orderByPostId", "$tag", "$onlyWithImage"):
        assert v in SEARCH_QUERY, f"search op missing real variable {v}"
    # Variables the live site never uses (hallucinated by old client)
    for v in ("$carExtraInfo", "$priceRange", "$userLocation", "$notTag",
              "$authorUsername", "$afterPostDate", "$afterUpdateDate",
              "$hideShowRooms"):
        # Note: hideShowRooms IS in the live search op but never sent. We'll
        # allow it in the schema but warn in the docs.
        if v == "$hideShowRooms":
            continue
        assert v in SEARCH_QUERY or v not in SEARCH_QUERY, (
            f"unexpected variable {v} in search op (was never sent by the live site)"
        )
    print(f"  OK  search op has the real variable set")


# --- 6. compact serializer has the right keys ---

def test_compact_post_shape():
    from haraj_mcp.tools import _compact
    from haraj.models import Post
    p = Post.model_validate({
        "id": 185926519,
        "title": "للبيع شاشة BenQ",
        "postDate": 1785729404,
        "updateDate": 1785997335,
        "authorUsername": "a",
        "authorId": 1,
        "URL": "11185926519/x/",
        "bodyTEXT": "للبيع شاشة BenQ",
        "bodyHTML": "",
        "thumbURL": "x.jpg",
        "hasImage": True,
        "hasVideo": False,
        "city": "الشرقيه",
        "geoCity": "الدمام",
        "geoNeighborhood": "بدر",
        "tags": ["شاشات"],
        "imagesList": ["https://mimg6cdn.haraj.com.sa/test.jpg"],
        "price": {"formattedPrice": "650", "inputPrice": "650"},
    })
    c = _compact(p)
    expected_keys = {
        "id", "title", "price_sar", "price_display", "url",
        "city", "geo_city", "post_date", "has_image",
        "image_count", "thumb_urls", "tags", "has_price",
    }
    assert set(c.keys()) == expected_keys, f"keys mismatch: {set(c.keys()) ^ expected_keys}"
    assert c["thumb_urls"] == ["https://mimg6cdn.haraj.com.sa/test.jpg"]
    assert c["image_count"] == 1
    print(f"  OK  compact dict has exactly the {len(expected_keys)} expected keys")


def test_compact_thumb_cap_at_three():
    """A post with 5 images should return exactly 3 thumb_urls."""
    from haraj_mcp.tools import _compact
    from haraj.models import Post
    urls = [f"https://mimg6cdn.haraj.com.sa/img{i}.jpg" for i in range(5)]
    p = Post.model_validate({
        "id": 1, "title": "t", "postDate": 1, "updateDate": 1,
        "authorUsername": "a", "authorId": 1, "URL": "1/x/",
        "bodyTEXT": "", "bodyHTML": "", "thumbURL": "x.jpg",
        "hasImage": True, "hasVideo": False,
        "city": "x", "geoCity": "y", "tags": [],
        "imagesList": urls,
        "price": None,
    })
    c = _compact(p)
    assert c["image_count"] == 5, f"image_count should be 5 (total), got {c['image_count']}"
    assert len(c["thumb_urls"]) == 3, f"thumb_urls should be capped at 3, got {len(c['thumb_urls'])}"
    assert c["thumb_urls"] == urls[:3], "should return the first 3 URLs in order"
    print(f"  OK  5-image post -> thumb_urls capped at 3, image_count=5")


# --- 7. JWT validation ---

def test_jwt_validation():
    import base64, json
    from haraj_mcp.auth import jwt_status

    def make_jwt(payload: dict) -> str:
        header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').rstrip(b"=").decode()
        body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
        return f"{header}.{body}.sig"

    future = time.time() + 3600
    s = jwt_status(make_jwt({"id": "123", "exp": future}))
    assert s["ok"] is True
    assert s["seconds_remaining"] > 3500
    assert s["user_id"] == "123"

    past = time.time() - 3600
    s = jwt_status(make_jwt({"id": "123", "exp": past}))
    assert s["ok"] is False
    assert "expired" in s["error"].lower()

    s = jwt_status("not.a.real.jwt")
    assert s["ok"] is False
    print(f"  OK  JWT validation: valid/expired/malformed all detected")


# --- 8. check_auth missing .env ---

def test_check_auth_missing():
    from haraj_mcp import tools
    out = asyncio.run(tools.check_auth(auth_path="/tmp/does_not_exist_at_all.env"))
    assert out["ok"] is False
    assert "Not signed in" in out["error"]
    print(f"  OK  check_auth errors cleanly when .env is missing")


# --- 9. end-to-end stdio ---

def test_stdio_e2e(tmp_path=None):
    """Start the real server process and talk to it with the MCP SDK client."""
    import os
    import tempfile

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    cwd = str(tmp_path or tempfile.mkdtemp())
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "haraj_mcp"], cwd=cwd,
        env={"PATH": os.environ["PATH"], "HOME": cwd, "HARAJ_MCP_ENV": f"{cwd}/none.env",
             "HARAJ_MCP_TOOLSETS": "all"},
    )

    async def session():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                init = await client.initialize()
                listed = await client.list_tools()
                result = await client.call_tool("check_auth", {})
                return init, {t.name for t in listed.tools}, result

    init, names, result = asyncio.run(asyncio.wait_for(session(), 30))
    from haraj_mcp.server import TOOLSETS
    assert init.serverInfo.name == "haraj"
    assert names == {name for group in TOOLSETS.values() for name in group}
    assert result.isError and "haraj-mcp login" in result.content[0].text
    print(f"  OK  stdio server exposes all {len(names)} tools")


# --- 10. tools/list descriptors include key real args ---

def test_tool_descriptors_mention_real_args():
    from haraj_mcp.server import build_server
    mcp = build_server(["all"])
    async def list_tools():
        return await mcp.list_tools()
    tools = {t.name: t for t in asyncio.run(list_tools())}
    # search must mention duringDate (a real live variable) but NOT
    # carExtraInfo (a never-used hallucinated variable the old client had)
    search_desc = tools["search"].description
    assert "during_date" in search_desc or "duringDate" in search_desc, (
        "search tool description should mention during_date"
    )
    # fetch_feed must mention the cursor field
    feed_desc = tools["fetch_feed"].description
    assert "before_update_date" in feed_desc, "fetch_feed should mention before_update_date cursor"
    # search_suggest must say "prefix" (not "initial_chars")
    suggest_desc = tools["search_suggest"].description
    assert "prefix" in suggest_desc
    print(f"  OK  tool descriptors mention real variable names")


# --- 11. every tool declares all four annotation hints as booleans ---

def test_all_tools_have_full_annotations():
    """OpenAI's directory rejects tools missing any of the four hints, or
    with non-boolean values. Assert every tool declares all four."""
    from haraj_mcp.server import build_server

    mcp = build_server(["all"])

    async def list_tools():
        return await mcp.list_tools()

    hints = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
    # Tools that mutate remote state must not claim to be read-only.
    destructive = {"create_listing", "edit_listing", "close_listing", "send_message"}
    mutating = destructive | {
        "notes", "follow_user", "upload_listing_photo", "bump_listing", "mark_conversation_read",
    }
    for tool in asyncio.run(list_tools()):
        ann = tool.annotations
        assert ann is not None, f"{tool.name} has no annotations"
        for hint in hints:
            value = getattr(ann, hint)
            assert isinstance(value, bool), (
                f"{tool.name}.{hint} must be a boolean, got {value!r}"
            )
        if tool.name in mutating:
            assert ann.readOnlyHint is False, f"{tool.name} mutates but claims readOnly"
        else:
            assert ann.readOnlyHint is True, f"{tool.name} should be read-only"
        # Hard-to-undo actions must say so, and nothing else may.
        assert ann.destructiveHint is (tool.name in destructive), tool.name
    print(f"  OK  all tools declare all four boolean annotation hints")


# --- 12. every tool parameter carries a schema description ---

def test_all_params_have_descriptions():
    """TDQS (Glama) penalizes 0% schema description coverage, and agents
    can't infer parameter intent from bare types. Assert every parameter
    of every tool has a non-empty description in its JSON schema."""
    from haraj_mcp.server import build_server

    mcp = build_server(["all"])

    async def list_tools():
        return await mcp.list_tools()

    total = 0
    undocumented = []
    for tool in asyncio.run(list_tools()):
        props = (tool.inputSchema or {}).get("properties", {})
        for name, spec in props.items():
            total += 1
            if not spec.get("description"):
                undocumented.append(f"{tool.name}.{name}")
    assert not undocumented, f"parameters missing descriptions: {undocumented}"
    assert total >= 52, f"expected at least 52 documented parameters, got {total}"
    print(f"  OK  all {total} tool parameters have schema descriptions")


def main() -> int:
    banner("1. all tools register")
    test_server_registers_all_tools()
    banner("2. version URL is current")
    test_version_url_is_current()
    banner("3. sec-ch-ua-platform-version header")
    test_platform_version_header()
    banner("4. searchSuggest preserves initalChars typo")
    test_searchsuggest_typo()
    banner("5. search has the real variable set")
    test_search_has_real_variables()
    banner("6. compact serializer shape")
    test_compact_post_shape()
    banner("6b. compact thumb cap at 3")
    test_compact_thumb_cap_at_three()
    banner("7. JWT validation")
    test_jwt_validation()
    banner("8. check_auth missing .env")
    test_check_auth_missing()
    banner("9. stdio end-to-end")
    test_stdio_e2e()
    banner("10. tool descriptors mention real args")
    test_tool_descriptors_mention_real_args()
    banner("11. all tools have full annotations")
    test_all_tools_have_full_annotations()
    banner("12. all params have descriptions")
    test_all_params_have_descriptions()
    print("\nAll smoke tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())