// Test the lost-response case without a network, DOM libraries or camera.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
let button;
globalThis.document = {
  createElement: () => ({classList:{toggle(){}}}),
  getElementById: () => ({after(el){ button = el; }})
};
let now = 100;
Object.defineProperty(globalThis, "performance", {value:{now:()=>now}});
const code = await readFile(new URL("../web/recording.js",import.meta.url),"utf8");
const {recordPanel} = await import("data:text/javascript;base64,"+Buffer.from(code).toString("base64"));
const id = "replay-0000111122223333";
const sequence = [
  {state:"idle"}, {state:"running",started_ms:2000}, null,
  {state:"ready",started_ms:2000,id}, {state:"ready",started_ms:2000,id}, null, {state:"ready",started_ms:Date.now()+5000,id}
];
let posts = 0;
globalThis.fetch = async (_,options) => {
  if (options.method==="POST") posts++;
  const status = sequence.shift();
  if (!status) throw new Error("temporary network error");
  return {ok:true,json:async()=>status};
};
let opened;
async function tick(visible=true) {
  now += 1000;
  recordPanel(visible,false,x=>{opened=x;});
  await new Promise(resolve=>setImmediate(resolve));
}
await tick();
assert.equal(button.disabled,false);
await button.onclick();
assert.equal(button.disabled,true);
await tick();
assert.equal(button.disabled,true);
await tick();
assert.equal(button.disabled,false);
button.onclick();
assert.equal(opened,id);
assert.equal(posts,1);
await tick(false);
await tick();
opened = null;
await button.onclick();
assert.equal(button.disabled,true);
await tick();
button.onclick();
assert.equal(opened,id);
assert.equal(posts,2);
