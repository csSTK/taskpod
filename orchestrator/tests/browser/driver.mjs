// Runs the snippets of test_browser.py in a headless Chromium: one JSON string per line on stdin is
// the body of an async function (page, context), one JSON line on stdout is what it returned.
import { createRequire } from "node:module";
import readline from "node:readline";

const { chromium } = createRequire(import.meta.url)(process.env.TASKPOD_PLAYWRIGHT);
const browser = await chromium.launch();
const context = await browser.newContext({ baseURL: process.argv[2] });
const page = await context.newPage();
page.setDefaultTimeout(15000);
const problems = [];
page.on("console", (m) => { if (m.type() === "error") problems.push(m.text()); });
page.on("pageerror", (e) => problems.push(String(e)));
const AsyncFunction = (async () => {}).constructor;
for await (const line of readline.createInterface({ input: process.stdin })) {
  let answer;
  try {
    answer = { value: await new AsyncFunction("page", "context", "problems", JSON.parse(line))(page, context, problems) };
  } catch (e) {
    answer = { error: String(e.stack || e) };
  }
  console.log(JSON.stringify(answer));
}
await browser.close();
