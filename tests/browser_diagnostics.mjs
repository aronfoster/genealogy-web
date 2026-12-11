import assert from "node:assert/strict";
import { mkdtemp, readdir, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import AxeBuilder from "@axe-core/playwright";
import {
  accessibility,
  failureScreenshots,
  screenshot,
} from "../scripts/browser_checks.mjs";

// Compare the reduced axe result mode with the full engine on the same page.
// Include the check and frame target so silently losing either fails the test.
const signatures = ({ violations }) =>
  violations.map(({ id, impact, nodes }) => [
    id,
    impact,
    nodes.map(({ target, any, all, none }) => [
      target,
      ...[any, all, none].map((checks) => checks.map((check) => check.id)),
    ]),
  ]);

export async function checkBrowserDiagnostics(page, browser, owner, reader) {
  const header =
    '<!doctype html><html lang="en"><title>Workshop control</title>';
  const bad =
    '<button></button><input><img src="data:,"><p style="color:#aaa;background:white">Contrast</p>';
  const frame = reader + "/control-frame";
  const controls = new Map([
    [frame, "<main><h1>Frame</h1>" + bad + "</main>"],
    [
      owner + "/good",
      "<main><h1>Workshop</h1><button>Continue</button></main>",
    ],
    [
      owner + "/bad",
      `<main><h1>Workshop</h1>${bad}<iframe title="Panel" src="${frame}"></iframe></main>`,
    ],
  ]);
  for (const [url, body] of controls)
    await page.route(url, (route) =>
      route.fulfill({ contentType: "text/html", body: header + body }),
    );
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({ width, height: 900 });
    for (const fixture of ["good", "bad"]) {
      await page.goto(owner + "/" + fixture);
      if (fixture === "bad")
        await page.frameLocator("iframe").locator("h1").waitFor();
      const tags = ["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"];
      for (const count of [0, 2, 3, 4]) {
        const full = new AxeBuilder({ page }),
          reduced = accessibility(page);
        if (count) {
          full.withTags(tags.slice(0, count));
          reduced.withTags(tags.slice(0, count));
        }
        const control = await full.analyze();
        assert.deepEqual(
          signatures(await reduced.analyze()),
          signatures(control),
        );
        if (fixture === "good") assert.deepEqual(control.violations, []);
        else {
          const ids = control.violations.map(({ id }) => id);
          for (const id of [
            "button-name",
            "label",
            "image-alt",
            "color-contrast",
          ])
            assert(ids.includes(id), id);
          assert(
            control.violations.some(({ nodes }) =>
              nodes.some(({ target }) => target.length > 1),
            ),
          );
        }
      }
    }
  }

  const previous = process.env.BROWSER_SCREENSHOTS;
  const directory = await mkdtemp(join(tmpdir(), "workshop-screenshots-"));
  try {
    const path = join(directory, "optional.png");
    delete process.env.BROWSER_SCREENSHOTS;
    await screenshot(page, { path });
    assert.deepEqual(await readdir(directory), []);
    process.env.BROWSER_SCREENSHOTS = "all";
    await screenshot(page, { path });
    assert((await stat(path)).size > 0);
    delete process.env.BROWSER_SCREENSHOTS;
    await failureScreenshots(browser, directory);
    assert((await stat(join(directory, "failure-0.png"))).size > 0);
  } finally {
    if (previous === undefined) delete process.env.BROWSER_SCREENSHOTS;
    else process.env.BROWSER_SCREENSHOTS = previous;
    await rm(directory, { recursive: true, force: true });
  }
}
