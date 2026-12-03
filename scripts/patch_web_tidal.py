#!/usr/bin/env python3
"""Reproducible, idempotent patcher for Berryaudio's pre-built web/www/assets/index.js.

Adds native TIDAL Connect UI support without requiring the React source repo:
- Event enum & toast notifications (tidal_connected / tidal_disconnected)
- Now-Playing external source detection ('tidal')
- TIDAL SVG icon in Source menu (oit) and Player source badge (v4e)
- Always-clickable TIDAL source tile (for first-time setup/PKCE login)
- /tidal route rendering TidalPage (credentials setup, PKCE Hi-Res login, status)
"""

from __future__ import annotations

import argparse
from pathlib import Path

DEFAULT_BUNDLE = (
    Path(__file__).resolve().parent.parent / "web" / "www" / "assets" / "index.js"
)

MARKER = "/*tcng-tidal-patch-v1*/"

TIDAL_ICON_DEF = (
    '/*tcng-tidal-icon*/const _TidalIcon=({size:e=24})=>b.jsx("svg",'
    '{width:e,height:e,viewBox:"0 0 24 24",fill:"currentColor","aria-hidden":"true",'
    'children:b.jsx("path",{d:"M12 4l4 4-4 4-4-4 4-4zm-8 0l4 4-4 4-4-4 4-4zm16 0l4 4-4 4-4-4 4-4zm-8 8l4 4-4 4-4-4 4-4z"})});'
)

TIDAL_PAGE_DEF = (
    'const TidalPage=()=>{const{request:rq}=wa(),nv=Pn(),[st,setSt]=p.useState(null),'
    '[cid,setCid]=p.useState(""),[pem,setPem]=p.useState(""),[authUrl,setAuthUrl]=p.useState(""),'
    '[redir,setRedir]=p.useState(""),[busy,setBusy]=p.useState(!1),[msg,setMsg]=p.useState(""),'
    '[err,setErr]=p.useState("");const load=p.useCallback(async()=>{try{const r=await rq("tidal.get_status");'
    'r&&setSt(r)}catch(e){setErr(String(e))}},[rq]);p.useEffect(()=>{load()},[load]);'
    'const saveCreds=async ev=>{ev.preventDefault();setBusy(!0);setErr("");setMsg("");try{'
    'const r=await rq("tidal.save_credentials",{client_id:cid,certificate_pem:pem});'
    'setSt(r);setPem("");setMsg("Credentials saved.")}catch(e){setErr(String(e))}finally{setBusy(!1)}};'
    'const startPkce=async()=>{setBusy(!0);setErr("");setMsg("");try{'
    'const r=await rq("tidal.start_pkce_login");setAuthUrl(r?.auth_url||"")}catch(e){setErr(String(e))}finally{setBusy(!1)}};'
    'const finishPkce=async ev=>{ev.preventDefault();setBusy(!0);setErr("");setMsg("");try{'
    'const r=await rq("tidal.complete_pkce_login",{redirect_url:redir});'
    'r?.status&&setSt(r.status);setAuthUrl("");setRedir("");setMsg("Hi-Res PKCE login completed.")}'
    'catch(e){setErr(String(e))}finally{setBusy(!1)}};'
    'const modeLabel=st?.mode==="hires"?"Hi-Res (24-bit/192 kHz)":st?.mode==="standard"?"Standard (16-bit/44.1 kHz)":"Setup required";'
    'return b.jsx("div",{className:"h-full overflow-auto p-5 flex justify-center",children:'
    'b.jsxs("div",{className:"w-full max-w-2xl space-y-4",children:['
    'b.jsxs("div",{className:"flex items-center justify-between",children:['
    'b.jsxs("div",{className:"flex items-center gap-3",children:[b.jsx(_TidalIcon,{size:28}),'
    'b.jsx("h1",{className:"text-xl font-bold",children:"TIDAL Connect"})]}),'
    'b.jsx("button",{onClick:()=>nv("/"),className:"px-3 py-1.5 rounded-lg bg-neutral-800 hover:bg-neutral-700 text-sm cursor-pointer",children:"Home"})]}),'
    'err&&b.jsx("div",{className:"p-3 rounded-lg bg-red-900/40 border border-red-700 text-sm text-red-200",children:err}),'
    'msg&&b.jsx("div",{className:"p-3 rounded-lg bg-emerald-900/40 border border-emerald-700 text-sm text-emerald-200",children:msg}),'
    'b.jsxs("div",{className:"p-4 rounded-xl bg-neutral-900/70 border border-neutral-800 space-y-1 text-sm",children:['
    'b.jsxs("div",{children:["Mode: ",b.jsx("strong",{children:modeLabel})]}),'
    'b.jsxs("div",{children:["Daemon: ",st?.running?"Running (mDNS visible)":"Stopped",st?.connected?` — Connected (${st.app_name||"TIDAL"})`:""]}),'
    'b.jsxs("div",{children:["Binary: ",st?.binary_installed?"Installed":"Missing (/usr/local/bin/tidal-connect-ng)"," | Cert: ",st?.has_certificate?"OK":"Missing"," | Client ID: ",st?.has_client_id?"OK":"Missing"," | PKCE: ",st?.has_pkce_session?"Active":"Not logged in"]})]}),'
    'b.jsxs("form",{onSubmit:startPkce,className:"p-4 rounded-xl bg-neutral-900/70 border border-neutral-800 space-y-3",children:['
    'b.jsx("h2",{className:"font-semibold",children:"Hi-Res PKCE Login (24-bit/192 kHz)"}),'
    'b.jsx("p",{className:"text-xs text-neutral-400",children:"Optional for standard 16/44.1 Connect, required once to unlock 24-bit/192 kHz streams."}),'
    '!authUrl?b.jsx("button",{type:"button",disabled:busy,onClick:startPkce,className:"px-4 py-2 rounded-lg bg-primary text-black font-medium text-sm cursor-pointer",children:st?.has_pkce_session?"Re-authenticate PKCE Session":"Start TIDAL PKCE Login"}):'
    'b.jsxs("div",{className:"space-y-2",children:['
    'b.jsx("a",{href:authUrl,target:"_blank",rel:"noreferrer",className:"block text-xs text-sky-400 underline break-all",children:authUrl}),'
    'b.jsx("input",{type:"text",value:redir,onChange:e=>setRedir(e.target.value),placeholder:"Paste redirected TIDAL URL here...",className:"w-full px-3 py-2 rounded-lg bg-neutral-950 border border-neutral-700 text-sm"}),'
    'b.jsx("button",{type:"button",disabled:busy||!redir,onClick:finishPkce,className:"px-4 py-2 rounded-lg bg-primary text-black font-medium text-sm cursor-pointer",children:"Complete PKCE Login"})]})]}),'
    'b.jsxs("form",{onSubmit:saveCreds,className:"p-4 rounded-xl bg-neutral-900/70 border border-neutral-800 space-y-3",children:['
    'b.jsx("h2",{className:"font-semibold",children:"Device Credentials (device.pem & clientid)"}),'
    'b.jsx("input",{type:"text",value:cid,onChange:e=>setCid(e.target.value),placeholder:"TIDAL Client ID (16 chars)",className:"w-full px-3 py-2 rounded-lg bg-neutral-950 border border-neutral-700 text-sm"}),'
    'b.jsx("textarea",{rows:4,value:pem,onChange:e=>setPem(e.target.value),placeholder:"Paste device.pem (CERTIFICATE + PRIVATE KEY) if not installed on disk...",className:"w-full px-3 py-2 rounded-lg bg-neutral-950 border border-neutral-700 text-xs font-mono"}),'
    'b.jsx("button",{type:"submit",disabled:busy||(!cid&&!pem),className:"px-4 py-2 rounded-lg bg-neutral-800 hover:bg-neutral-700 text-sm cursor-pointer",children:"Save Credentials"})]})]})})};'
)

REPLACEMENTS: list[tuple[str, str, str]] = [
    (
        "toast_enum",
        'e.SPOTIFY_CONNECTED="spotify_connected",e.SPOTIFY_DISCONNECTED="spotify_disconnected"',
        'e.SPOTIFY_CONNECTED="spotify_connected",e.SPOTIFY_DISCONNECTED="spotify_disconnected",e.TIDAL_CONNECTED="tidal_connected",e.TIDAL_DISCONNECTED="tidal_disconnected"',
    ),
    (
        "toast_switch",
        'case Re.SPOTIFY_CONNECTED:Ot.custom(i=>b.jsx(Nt,{id:i,title:`Spotify user ${n.name} connected`,variant:"success"}));break;case Re.SPOTIFY_DISCONNECTED:Ot.custom(i=>b.jsx(Nt,{id:i,title:`Spotify user ${n.name} disconnected`,variant:"warning"}));break;',
        'case Re.SPOTIFY_CONNECTED:Ot.custom(i=>b.jsx(Nt,{id:i,title:`Spotify user ${n.name} connected`,variant:"success"}));break;case Re.SPOTIFY_DISCONNECTED:Ot.custom(i=>b.jsx(Nt,{id:i,title:`Spotify user ${n.name} disconnected`,variant:"warning"}));break;case Re.TIDAL_CONNECTED:Ot.custom(i=>b.jsx(Nt,{id:i,title:`TIDAL connected (${n.name})`,variant:"success"}));break;case Re.TIDAL_DISCONNECTED:Ot.custom(i=>b.jsx(Nt,{id:i,title:`TIDAL disconnected (${n.name})`,variant:"warning"}));break;',
    ),
    (
        "player_external_sources",
        'c=["bluetooth","spotify","shairportsync","usbdac","multiroom"].includes(n.uri)',
        'c=["bluetooth","spotify","shairportsync","tidal","usbdac","multiroom"].includes(n.uri)',
    ),
    (
        "player_badge_icon",
        "spotify:b.jsx(D9,{weight:Q,size:le}),shairportsync:b.jsx(x9,{weight:Q,size:le})",
        "spotify:b.jsx(D9,{weight:Q,size:le}),shairportsync:b.jsx(x9,{weight:Q,size:le}),tidal:b.jsx(_TidalIcon,{size:le})",
    ),
    (
        "source_menu_icon",
        "spotify:b.jsx(D9,{weight:Q,size:Li}),shairportsync:b.jsx(x9,{weight:Q,size:Li})",
        "spotify:b.jsx(D9,{weight:Q,size:Li}),shairportsync:b.jsx(x9,{weight:Q,size:Li}),tidal:b.jsx(_TidalIcon,{size:Li})",
    ),
    (
        "source_tile_clickable",
        'button",{disabled:!s.enabled,onClick:()=>o(s)',
        'button",{disabled:!s.enabled&&s.uri!=="tidal",onClick:()=>o(s)',
    ),
    (
        "router_tidal_route",
        'b.jsx(hr,{path:"/shairportsync",element:b.jsx(Vg,{})})',
        'b.jsx(hr,{path:"/shairportsync",element:b.jsx(Vg,{})}),b.jsx(hr,{path:"/tidal",element:b.jsx(TidalPage,{})})',
    ),
]


def patch_bundle(content: str) -> str:
    if MARKER in content:
        return content

    # Inject TidalIcon & TidalPage right before Router declaration `path:"/shairportsync"`'s parent `Vg`
    # `b.jsx(hr,{path:"/"` is inside a render call; place helpers right before `sit=Object.freeze` or after `wa=`
    anchor = 'wa=()=>{const e=et()'
    idx = content.find(anchor)
    if idx == -1:
        raise ValueError("Missing anchor 'wa_hook'")

    top_anchor = "};function mJ(){"
    if content.count(top_anchor) != 1:
        raise ValueError("Missing unique anchor '};function mJ(){'")

    updated = content.replace(top_anchor, "};" + TIDAL_ICON_DEF + TIDAL_PAGE_DEF + "function mJ(){", 1)

    for name, target, replacement in REPLACEMENTS:
        count = updated.count(target)
        if count != 1:
            raise ValueError(
                f"Anchor '{name}' expected 1 match in bundle, found {count}"
            )
        updated = updated.replace(target, replacement, 1)

    return MARKER + updated


def main() -> int:
    parser = argparse.ArgumentParser(description="Patch Berryaudio web bundle for TIDAL Connect")
    parser.add_argument("--bundle", type=Path, default=DEFAULT_BUNDLE)
    parser.add_argument("--check", action="store_true", help="Verify patch state/anchors without writing")
    args = parser.parse_args()

    original = args.bundle.read_text(encoding="utf-8")
    if MARKER in original:
        print(f"Already patched: {args.bundle}")
        return 0

    patched = patch_bundle(original)
    if args.check:
        print(f"Anchors verified cleanly for: {args.bundle}")
        return 0

    backup = args.bundle.with_suffix(".js.orig")
    if not backup.exists():
        backup.write_text(original, encoding="utf-8")
    args.bundle.write_text(patched, encoding="utf-8")
    print(f"Patched {args.bundle} (backup: {backup})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
