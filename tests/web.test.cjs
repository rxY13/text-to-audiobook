const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

test("import BOM and GB18030 books twice and recover connection", async () => {
  const nodes = new Map();
  const element = id => {
    if (!nodes.has(id)) nodes.set(id, {
      value: "", classList: { add() {}, remove() {} },
    });
    return nodes.get(id);
  };
  const context = {
    document: { getElementById: element, querySelector: element, querySelectorAll: () => [], addEventListener() {} },
    TextDecoder, URLSearchParams, location: { hash: "" },
    clearTimeout() {}, setTimeout() {}, setInterval() {},
    fetch: () => new Promise(() => {}),
  };
  vm.runInNewContext(fs.readFileSync("web/app.js", "utf8"), context);
  const input = element("book-file");
  for (const bytes of [Buffer.from("\ufeff中文", "utf16le"),
                       Buffer.from("\ufeff中文"), Buffer.from("d6d0cec4", "hex")]) {
    for (let repeat = 0; repeat < 2; repeat++) {
      input.files = [{ name: "故事.txt", arrayBuffer: async () => Uint8Array.from(bytes).buffer }];
      input.value = "故事.txt";
      element("book-text").value = "";
      await input.onchange({ target: input });
      assert.equal(element("book-text").value, "中文");
      assert.equal(input.value, "");
    }
  }
  context.fetch = async () => new Response("<html>", { status: 502 });
  await assert.rejects(context.refreshJobs(), /502/);
  element("connection").textContent = "连接已中断";
  context.fetch = async () => new Response("[]");
  await context.refreshJobs();
  assert.equal(element("connection").textContent, "服务已连接");
});
