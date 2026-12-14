// Minimaler HA-WebSocket-Aufruf: node ws.mjs '<json-befehl>' ['<json-befehl>' ...]
// HASS_URL / HASS_TOKEN aus der Umgebung. Gibt je Befehl das Ergebnis als JSON aus.
const url = process.env.HASS_URL.replace(/^http/, 'ws') + '/api/websocket';
const cmds = process.argv.slice(2).map((c) => JSON.parse(c));
const ws = new WebSocket(url);
let id = 0;
const pending = new Map();
ws.onmessage = (ev) => {
  const m = JSON.parse(ev.data);
  if (m.type === 'auth_required') ws.send(JSON.stringify({ type: 'auth', access_token: process.env.HASS_TOKEN }));
  else if (m.type === 'auth_invalid') { console.error('auth_invalid'); process.exit(2); }
  else if (m.type === 'auth_ok') run();
  else if (m.type === 'result' && pending.has(m.id)) pending.get(m.id)(m);
};
async function run() {
  let rc = 0;
  const aus = [];
  for (const c of cmds) {
    const r = await new Promise((res) => { const i = ++id; pending.set(i, res); ws.send(JSON.stringify({ ...c, id: i })); });
    if (!r.success) rc = 1;
    aus.push(JSON.stringify(r.success ? r.result : { error: r.error }));
  }
  ws.close();
  // Erst beenden, wenn die Ausgabe wirklich geschrieben ist: stdout an einer Pipe
  // ist in Node asynchron, process.exit() direkt nach console.log schneidet große
  // Antworten mitten im JSON ab (gesehen: Abbruch bei genau 256 KiB).
  process.stdout.write(aus.join('\n') + '\n', () => process.exit(rc));
}
