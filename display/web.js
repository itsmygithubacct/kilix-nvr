"use strict";
const $ = id => document.getElementById(id);
const names = {live:"Live cameras", review:"Review", recordings:"Recordings"};
let cameras = [], tab = "live", offset = 0, version = 0, timer, movie;
function node(tag, text, cls) {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = text;
    if (cls) el.className = cls;
    return el;
}
const url = (path, params) => "/api/" + path + "?" + new URLSearchParams(params);
async function api(path, params={}, post=false) {
    const res = await fetch(url(path, post ? {} : params), post ? {
        method:"POST", headers:{"X-Kilix-Request":"1","Content-Type":"application/json"},
        body:JSON.stringify(params)
    } : {});
    if (res.status === 401) signed(false);
    if (!res.ok) throw Error(await res.json());
    return res;
}
function run(fn) {
    return async event => {
        try { await fn(event); } catch(e) { $("status").textContent = e.message; }
    };
}
function clear() {
    version++;
    clearTimeout(timer);
    $("content").replaceChildren();
    if (movie) URL.revokeObjectURL(movie);
    movie = null;
    $("more").hidden = true;
    $("status").textContent = "";
}
function signed(ok) {
    clear();
    $("login").hidden = ok;
    $("workspace").hidden = $("logout").hidden = document.querySelector("nav").hidden = !ok;
    if (!ok) $("login").elements.password.value = "";
}
async function init() {
    cameras = await (await api("cameras")).json();
    signed(true);
    select("live");
}
$("login").onsubmit = run(async e => {
    e.preventDefault();
    await api("login", Object.fromEntries(new FormData(e.target)), true);
    e.target.reset();
    await init();
});
$("logout").onclick = run(async () => { await api("logout", {}, true); signed(false); });
function localDate(d) {
    return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,10);
}
function select(next) {
    const previous = $("camera").value;
    tab = next;
    $("title").textContent = names[tab];
    for (const b of document.querySelectorAll("[data-tab]"))
        b.setAttribute("aria-current", b.dataset.tab === tab ? "page" : "false");
    $("camera").replaceChildren();
    if (tab !== "recordings") $("camera").add(new Option("All cameras",""));
    for (const c of cameras) $("camera").add(new Option(c,c));
    if (cameras.includes(previous)) $("camera").value = previous;
    $("dateField").hidden = tab === "live";
    $("date").value = tab === "recordings" ? localDate(new Date()) : "";
    $("date").required = tab === "recordings";
    for (const el of document.querySelectorAll(".reviewFilter")) el.hidden = tab !== "review";
    $("apply").hidden = tab === "live";
    run(render)();
}
for (const b of document.querySelectorAll("[data-tab]")) b.onclick = () => select(b.dataset.tab);
$("filters").onsubmit = run(async e => { e.preventDefault(); await render(); });
$("camera").onchange = run(render);
async function render() {
    clear();
    offset = 0;
    if (tab === "review") return review();
    if (!cameras.length) { $("status").textContent = "No cameras configured."; return; }
    if (tab === "recordings") return recordings();
    const grid = node("div", undefined, "grid");
    $("content").append(grid);
    const camera = $("camera").value, generation = version, frames = [];
    for (const c of camera ? [camera] : cameras) {
        const tile = node("article", undefined, "tile"), img = node("img"), button = node("button",c);
        img.alt = c + " · preview unavailable";
        button.onclick = () => { $("camera").value = camera ? "" : c; run(render)(); };
        tile.append(img,button); grid.append(tile);
        if (camera) img.src = url("live",{camera:c});
        else frames.push([img,c]);
    }
    // Short JPEG requests let grids exceed the browser's persistent HTTP connection limit.
    async function refresh() {
        if (generation !== version) return;
        await Promise.all(frames.map(([img,c]) => new Promise(done => {
            img.onload = img.onerror = done;
            img.src = url("frame",{camera:c,t:Date.now()});
        })));
        if (generation === version) timer = setTimeout(refresh,1000);
    }
    if (!camera) refresh();
}
async function review() {
    const g = version, q = {offset};
    for (const key of ["camera","date","kind","reviewed","label","zone"]) q[key] = $(key).value;
    const data = await (await api("review",q)).json();
    if (g !== version) return;
    for (const r of data.items) {
        const card = node("article",undefined,r.reviewed ? "event" : "event new"), img = node("img"), details = node("div");
        img.alt = "Snapshot unavailable"; img.loading = "lazy";
        img.src = url("thumbnail",{id:r.id,kind:r.kind});
        details.append(node("strong",r.camera+" · "+r.labels.join(", ")),node("br"),
            node("small",[new Date(r.at*1000).toLocaleString(),r.kind,r.detector,...r.zones].filter(Boolean).join(" · ")));
        const mark = node("button");
        const show = () => {
            mark.textContent = r.reviewed ? "Mark new" : "Mark reviewed";
            card.classList.toggle("new", !r.reviewed);
        };
        show();
        mark.onclick = run(async () => {
            await api("reviewed",{id:String(r.id), at:String(r.at), camera:r.camera, kind:r.kind,
                                  reviewed:r.reviewed ? "0" : "1"},true);
            r.reviewed = !r.reviewed; show();
        });
        card.append(img,details,mark); $("content").append(card);
    }
    if (!offset && !data.items.length) $("status").textContent = "No matching activity.";
    offset += data.items.length;
    $("more").hidden = !data.more;
}
$("markAll").onclick = run(async () => {
    const q = {};
    for (const key of ["camera","date","kind","label","zone"]) q[key] = $(key).value;
    const {marked} = await (await api("reviewed-all",q,true)).json();
    await render();
    $("status").textContent = marked + (marked === 1 ? " item" : " items") + " marked reviewed.";
});
$("more").onclick = run(async () => { $("more").disabled = true; try { await review(); } finally { $("more").disabled = false; } });
async function recordings() {
    const camera = $("camera").value, date = $("date").value, g = version;
    const rows = await (await api("recordings",{camera,date})).json();
    if (version !== g) return;
    if (!rows.length) { $("status").textContent = "No recordings for this date."; return; }
    const content = $("content"), player = node("video"), list = node("select");
    player.controls = true;
    const clock = at => new Date(at*1000).toLocaleTimeString();
    rows.forEach(r => list.add(new Option(clock(r.start)+" – "+clock(r.end)+" · "+r.source)));
    const track = node("canvas"), seek = node("input"), position = node("output");
    const first = rows[0].start, last = Math.max(...rows.map(r => r.end));
    track.width = 1600; track.height = 18; track.className = "coverage";
    track.setAttribute("aria-label","Retained footage");
    const ctx = track.getContext("2d");
    ctx.fillStyle = "#304239"; ctx.fillRect(0,0,track.width,track.height);
    ctx.fillStyle = "#85ba99";
    for (const r of rows) {
        ctx.fillRect((r.start-first)/(last-first)*track.width, 0,
                     Math.max(1,(r.end-r.start)/(last-first)*track.width), track.height);
    }
    seek.type = "range"; seek.min = first; seek.max = last; seek.step = "any";
    seek.setAttribute("aria-label","Recording time"); seek.id = "times";
    let playAt = null;
    function seekTime(at) {
        seek.value = at; position.value = clock(at);
        let index = -1;
        for (const source of ["segment", "clip", "partial"]) {
            index = rows.findIndex(r => r.source === source && r.start <= at && at < r.end);
            if (index >= 0) break;
        }
        list.selectedIndex = index;
        play.disabled = index < 0;
        playAt = index < 0 ? null : at;
        if (index < 0) position.value += " · No recording";
        else range(false);
    }
    seek.oninput = () => seekTime(Number(seek.value));
    track.onclick = e => seekTime(first + (last-first)*e.offsetX/track.clientWidth);
    const picker = node("label","Recording");
    picker.append(list);
    const play = node("button","Play"), row = node("div",undefined,"row");
    row.append(picker,play);
    const form = node("form"), inputs = ["From","Until"].map(title => {
        const label = node("label",title), input = node("input");
        input.type = "datetime-local"; input.required = true; input.step = .001;
        label.append(input); form.append(label); return input;
    });
    function range(reset=true) {
        const r = rows[list.selectedIndex];
        if (reset) { seek.value = r.start; position.value = clock(r.start); playAt = null; play.disabled = false; }
        [r.start,r.end].forEach((v,i) => {
            const d = new Date(v*1000);
            inputs[i].value = new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,23);
        });
    }
    list.onchange = range; range();
    play.onclick = run(async () => {
        play.disabled = true; $("status").textContent = "Preparing playback…";
        try {
            const r = rows[list.selectedIndex], params = {camera,start:r.start,source:r.source};
            if (playAt !== null) params.at = playAt;
            const blob = await (await api("play",params)).blob();
            if (version !== g) return;
            if (movie) URL.revokeObjectURL(movie);
            movie = URL.createObjectURL(blob); player.src = movie;
            $("status").textContent = ""; await player.play();
        } finally { play.disabled = list.selectedIndex < 0; }
    });
    const speedLabel = node("label","Speed"), speed = node("select");
    for (const [value,text] of [["1","Real time"],["10","10× timelapse"],["60","60× timelapse"],
                                ["300","300× timelapse"],["1800","1800× timelapse"]])
        speed.add(new Option(text,value));
    speedLabel.append(speed); form.append(speedLabel);
    form.append(node("button","Export MP4"));
    form.onsubmit = run(async e => {
        e.preventDefault();
        const [start,end] = inputs.map(i=>new Date(i.value).getTime()/1000);
        if (!(end > start)) throw Error("End must be after start.");
        window.location.assign(url("export",{camera,start,end,speed:speed.value}));
    });
    content.append(track,seek,position,row,player,node("h2","Export a time range"),form);
}
init().catch(e => { if ($("login").hidden) $("status").textContent = e.message; });
