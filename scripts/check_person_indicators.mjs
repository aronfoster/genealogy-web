import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { chromium } from "playwright";
import packagedChromium from "@sparticuz/chromium";
import {
  accessibility,
  screenshot,
  failureScreenshots,
} from "./browser_checks.mjs";
import { indicatorLabel } from "./indicator_labels.mjs";

import { browserInputs } from "./browser_inputs.mjs";
const inputs = browserInputs();
const slaveHelp = "Records document this person’s enslavement.";
const base = process.env.INDICATOR_TEST_URL;
assert(base, "Run through scripts/check_person_indicators.py");
const browser = await chromium.launch({
  executablePath: await packagedChromium.executablePath(),
  args: packagedChromium.args.filter(
    (arg) => !arg.startsWith("--disable-features="),
  ),
  headless: true,
});

async function checkHeadingOrder(container, headingSelector) {
  assert(
    await container.evaluate((el, selector) => {
      const heading = el.querySelector(selector);
      const indicators = el.querySelectorAll(
        ".person-membership, .person-attributes",
      );
      return [...indicators].every(
        (indicator) =>
          Boolean(
            heading.compareDocumentPosition(indicator) &
            Node.DOCUMENT_POSITION_FOLLOWING,
          ) &&
          indicator.getBoundingClientRect().top >=
            heading.getBoundingClientRect().bottom,
      );
    }, headingSelector),
    "Indicators follow the heading in reading order and follow it visually",
  );
  const accessible = await container.ariaSnapshot();
  const headingPosition = accessible.indexOf("heading ");
  assert(headingPosition >= 0);
  for (const text of await container
    .locator(".person-indicators summary[aria-label]")
    .evaluateAll((items) =>
      items.map((el) => el.getAttribute("aria-label") || el.textContent),
    )) {
    assert(
      accessible.indexOf(text.trim(), headingPosition) > headingPosition,
      `Heading navigation can read forward to ${text.trim()}`,
    );
  }
}

try {
  const context = await browser.newContext();
  const page = await context.newPage();
  await mkdir("test-results/person-indicators", { recursive: true });
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({ width, height: 1000 });
    await page.goto(base + "/indicator-review");
    await page.locator(".person-card").first().waitFor();
    await page.evaluate(() => document.fonts.ready);
    assert.equal(await page.locator(".person-card").count(), 13);
    const headerHeights = await page
      .locator(".person-membership")
      .evaluateAll((items) =>
        items.map((item) => item.getBoundingClientRect().height),
      );
    assert(Math.max(...headerHeights) <= 42, "Membership remains compact");
    assert.equal(await page.locator(".membership-other").count(), 0);
    assert.equal(await page.locator(".membership-possible circle").count(), 2);
    assert.equal(
      await page
        .locator(".person-icon [aria-label], .person-icon title")
        .count(),
      0,
      "Decorative art has no second name or browser tooltip",
    );
    assert(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    );
    for (const card of await page.locator(".person-card").all()) {
      await checkHeadingOrder(card, "h3");
      assert.equal(
        await card.evaluate((el) => getComputedStyle(el).borderStyle),
        "solid",
      );
    }
    const overlap = page.locator(".person-card").nth(5);
    const accessible = await overlap.ariaSnapshot();
    for (const text of ["Deceased", "Died in childhood", "Slave"]) {
      assert(accessible.includes(text), text);
    }
    assert(
      !accessible.includes('img "'),
      "Visible labels replace redundant SVG announcements",
    );
    assert.equal(
      await page
        .locator(".person-card")
        .nth(8)
        .locator(".person-attributes")
        .count(),
      0,
    );
    const summaries = page.locator(".person-card summary");
    const labels = await summaries.evaluateAll((items) =>
      items.map((item) => item.getAttribute("aria-label")),
    );
    assert.deepEqual([...new Set(labels)].sort(), [
      "Child",
      "Deceased",
      "Died in childhood",
      "Died in infancy",
      "Family tree",
      "Female",
      "Female (inferred from name)",
      "Living",
      "Male",
      "Male (inferred from name)",
      "Possible family connection",
      "Presumed deceased",
      "Slave",
    ]);
    assert.deepEqual(
      await summaries.locator(".indicator-tooltip").allTextContents(),
      labels,
      "Hover labels and accessible names have the same short copy",
    );
    const first = summaries.first();
    const tooltip = first.locator(".indicator-tooltip");
    const panel = first.locator("..").locator(".indicator-panel");
    await first.hover();
    assert(await tooltip.isVisible());
    assert.equal(await tooltip.innerText(), "Family tree");
    assert.equal(
      await panel.isVisible(),
      false,
      "Hover shows no expanded help",
    );
    await tooltip.hover();
    assert(await tooltip.isVisible(), "Pointer can move into the hover label");
    await page.keyboard.press("Escape");
    assert.equal(
      await tooltip.isVisible(),
      false,
      "Escape dismisses the hover label without requiring focus",
    );
    await page.locator("h1").hover();
    await page.locator(".person-card h3 a").first().focus();
    await page.keyboard.press("Tab");
    assert(await first.evaluate((el) => el === document.activeElement));
    assert(await tooltip.isVisible(), "Keyboard focus shows the short label");
    assert.equal(await panel.isVisible(), false);
    if (width === 1280)
      await screenshot(page, {
        path: "test-results/person-indicators/keyboard-hover-label.png",
      });
    await page.keyboard.press("Enter");
    assert((await first.locator("..").getAttribute("open")) !== null);
    assert(await panel.isVisible());
    assert.equal(await tooltip.isVisible(), false);
    await page.keyboard.press("Escape");
    assert.equal(await first.locator("..").getAttribute("open"), null);
    assert.equal(await tooltip.isVisible(), false);
    assert(await first.evaluate((el) => el === document.activeElement));
    await first.click();
    assert(await panel.isVisible());
    await page.locator("h1").click();
    assert.equal(await first.locator("..").getAttribute("open"), null);
    assert((await first.ariaSnapshot()).includes("Family tree"));

    const inferred = page.getByRole("button", {
      name: "Male (inferred from name)",
      exact: true,
    });
    await inferred.focus();
    assert.doesNotMatch(
      await inferred.ariaSnapshot(),
      /Social Security|Supporting evidence/,
    );
    await page.keyboard.press("Enter");
    const inference = inferred.locator("..");
    assert.match(
      await inference.innerText(),
      /Social Security.*recorded-name share/s,
    );
    assert.equal(
      (await inference.ariaSnapshot()).match(/Male \(inferred from name\)/g)
        ?.length,
      1,
    );
    await page.keyboard.press("Tab");
    const evidence = inference.getByRole("link", {
      name: "Record used for this inference",
    });
    assert(await evidence.evaluate((el) => el === document.activeElement));
    assert.match(await evidence.getAttribute("href"), /^\/assertions\//);
    await page.keyboard.press("Escape");
    assert(await inferred.evaluate((el) => el === document.activeElement));
    assert.equal(await evidence.isVisible(), false);
    const axe = await accessibility(page)
      .withTags(["wcag2a", "wcag2aa", "wcag21aa"])
      .analyze();
    assert.deepEqual(axe.violations, []);
    await screenshot(page, {
      path: `test-results/person-indicators/cards-${width}.png`,
      fullPage: true,
    });
    await writeFile(
      `test-results/person-indicators/accessible-${width}.txt`,
      await page.locator("main").ariaSnapshot(),
    );
    await page.goto(base + "/indicator-profile");
    await page.evaluate(() => document.fonts.ready);
    const profileHeading = page.locator(".person-heading:has(h1)");
    await checkHeadingOrder(profileHeading, "h1");
    assert.equal(
      await profileHeading
        .getByRole("button", { name: "Slave", exact: true })
        .count(),
      1,
    );
    const miniCard = page.locator("aside .person-card");
    await checkHeadingOrder(miniCard, "h3");
    assert.equal(
      await miniCard
        .getByRole("button", { name: "Female", exact: true })
        .count(),
      1,
    );
    assert(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    );
    const profileAxe = await accessibility(page)
      .withTags(["wcag2a", "wcag2aa", "wcag21aa"])
      .analyze();
    assert.deepEqual(profileAxe.violations, []);
    await screenshot(page, {
      path: `test-results/person-indicators/profile-${width}.png`,
      fullPage: true,
    });
  }

  await page.setViewportSize({ width: 1280, height: 1000 });
  await page.goto(base + "/indicator-review");
  for (const [name, copy] of [
    [
      "Living",
      "Reported living as of 2026-03-17. This report is due for review by 2028-04-23.",
    ],
    [
      "Presumed deceased",
      "Evidence places the birth before 1916. No death record or date is available here.",
    ],
  ]) {
    const summary = page.getByRole("button", { name, exact: true }).first();
    await summary.click();
    assert.equal(
      await summary.locator("..").locator(".indicator-panel p").innerText(),
      copy,
    );
  }

  const childhood = page.getByRole("button", {
    name: "Died in childhood",
    exact: true,
  });
  await childhood.click();
  const childhoodPanel = childhood.locator("..").locator(".indicator-panel");
  await childhoodPanel.locator("p").dblclick();
  assert(
    await childhoodPanel.isVisible(),
    "Mouse press on explanation text leaves it open",
  );
  assert(
    await page.evaluate(() => window.getSelection().toString().length > 0),
  );
  const neighbor = page.getByRole("button", {
    name: "Slave",
    exact: true,
  });
  await neighbor.hover();
  const neighborTooltip = neighbor.locator(".indicator-tooltip");
  assert(
    await neighborTooltip.isVisible(),
    "Another icon still has hover help",
  );
  assert(
    await childhoodPanel.isVisible(),
    "Hovering another icon leaves the open explanation in place",
  );
  assert(
    (await neighborTooltip.boundingBox()).y <
      (await childhoodPanel.boundingBox()).y,
  );

  const paragraph = childhoodPanel.locator("p");
  const text = await paragraph.evaluate((el) => {
    const range = document.createRange();
    range.setStart(el.firstChild, 0);
    range.setEnd(el.firstChild, 1);
    const { x, y, height } = range.getBoundingClientRect();
    return { x, y, height };
  });
  const panelBox = await childhoodPanel.boundingBox();
  const outsideX = panelBox.x + panelBox.width + 10;
  const textY = text.y + text.height / 2;
  await page.mouse.click(text.x, textY);
  await page.mouse.down();
  await page.mouse.move(outsideX, textY, { steps: 10 });
  await page.mouse.up();
  assert(
    await childhoodPanel.isVisible(),
    "Dragging text outside keeps help open",
  );
  assert(
    await paragraph.evaluate(
      (el) =>
        el.contains(window.getSelection().anchorNode) &&
        !window.getSelection().isCollapsed,
    ),
    "The drag selects explanation text",
  );
  await page.mouse.click(outsideX, textY);
  assert.equal(
    await childhoodPanel.isVisible(),
    false,
    "An outside click closes help",
  );
  await childhood.click();

  const evidenceLink = childhoodPanel.getByRole("link", {
    name: "Supporting evidence",
  });
  const evidenceUrl = new URL(await evidenceLink.getAttribute("href"), base)
    .href;
  await page.route(evidenceUrl, (route) =>
    route.fulfill({ body: "Synthetic evidence destination" }),
  );
  await Promise.all([page.waitForURL(evidenceUrl), evidenceLink.click()]);
  assert.match(
    await page.locator("body").innerText(),
    /Synthetic evidence destination/,
  );

  await page.goto(base + "/indicator-review");
  await neighbor.click();
  const slavePanel = neighbor.locator("..").locator(".indicator-panel");
  assert.equal(await slavePanel.locator("strong").innerText(), "Slave");
  assert.equal(await slavePanel.locator("p").innerText(), slaveHelp);

  const touchContext = await browser.newContext({
    viewport: { width: 320, height: 900 },
    hasTouch: true,
  });
  const touch = await touchContext.newPage();
  await touch.goto(base + "/indicator-review");
  const touchSummary = touch.locator(".person-card summary").first();
  const touchPanel = touchSummary.locator("..").locator(".indicator-panel");
  assert.equal(await touchPanel.isVisible(), false);
  await touchSummary.tap();
  assert(await touchPanel.isVisible());
  assert.match(
    await touchPanel.innerText(),
    /including spouses and adopted children/,
  );
  await touchPanel.locator("p").tap();
  assert(
    await touchPanel.isVisible(),
    "Touching explanation text leaves it open",
  );
  await screenshot(touch, {
    path: "test-results/person-indicators/touch-explanation.png",
  });
  await touchSummary.tap();
  assert.equal(await touchPanel.isVisible(), false);
  assert.equal(
    (await touch.goto(base + "/about#person-indicators")).status(),
    200,
  );
  const legend = await touch.locator("#person-indicators").innerText();
  assert.match(legend, /Tap it or press Enter/);
  assert.match(legend, /historical first-name usage/);
  assert.match(legend, /more than 110 years/);
  assert.doesNotMatch(legend, /Other person in records|independent of family/i);
  const slaveLegend = touch.locator(".indicator-legend li").filter({
    has: touch.locator("strong").filter({ hasText: /^Slave:$/ }),
  });
  assert.equal(await slaveLegend.innerText(), `Slave: ${slaveHelp}`);
  const noScripts = await browser.newContext({
    javaScriptEnabled: false,
    viewport: { width: 1280, height: 1000 },
  });
  const native = await noScripts.newPage();
  await native.goto(base + "/indicator-review");
  const nativeOpen = native.getByRole("button", {
    name: "Died in childhood",
    exact: true,
  });
  const nativeFocused = native.getByRole("button", {
    name: "Slave",
    exact: true,
  });
  await nativeOpen.focus();
  await native.keyboard.press("Enter");
  await native.keyboard.press("Tab"); // Supporting evidence.
  await native.keyboard.press("Tab"); // Next icon.
  assert(await nativeFocused.evaluate((el) => el === document.activeElement));
  await nativeOpen.hover();
  assert(
    await nativeFocused.locator(".indicator-tooltip").isVisible(),
    "Hover on an open disclosure leaves the sibling's keyboard label visible without JS",
  );
  const noHover = await browser.newContext({
    javaScriptEnabled: false,
    isMobile: true,
    hasTouch: true,
    viewport: { width: 390, height: 1000 },
  });
  const keyboard = await noHover.newPage();
  await keyboard.goto(base + "/indicator-review");
  assert.equal(
    await keyboard.evaluate(() => matchMedia("(hover:hover)").matches),
    false,
  );
  const keyboardOpen = keyboard.getByRole("button", {
    name: "Died in childhood",
    exact: true,
  });
  await keyboardOpen.focus();
  await keyboard.keyboard.press("Enter");
  await keyboard.keyboard.press("Tab"); // Supporting evidence.
  await keyboard.keyboard.press("Tab"); // Next icon.
  const openPanel = await keyboardOpen
    .locator("..")
    .locator(".indicator-panel")
    .boundingBox();
  const focusedLabel = await keyboard
    .getByRole("button", { name: "Slave", exact: true })
    .locator(".indicator-tooltip")
    .boundingBox();
  assert(
    openPanel && focusedLabel,
    "The explanation and the next icon's keyboard label are both shown",
  );
  assert(
    focusedLabel.y + focusedLabel.height <= openPanel.y,
    "Without hover or JS, the keyboard label stays clear of the open explanation",
  );
  // Keep the context until browser shutdown: the packaged single-process
  // Chromium cannot close one context while another remains active.
  if (process.env.INDICATOR_ACTUAL) {
    const actual = inputs.actual;
    assert.deepEqual(
      actual
        .filter((entry) => entry.reviewed)
        .map((entry) => entry.id)
        .sort(),
      inputs.reviewed,
      "Every currently permitted reviewed identity must be rendered",
    );
    for (const width of [1280, 390, 320]) {
      await page.setViewportSize({ width, height: 1000 });
      await page.goto(base + "/indicator-actual");
      await page.evaluate(() => document.fonts.ready);
      for (const entry of actual.filter((entry) => entry.reviewed)) {
        const card = page.locator(".person-card").filter({
          has: page.locator(`h3 a[href="/people/${entry.id}"]`),
        });
        assert.equal(await card.count(), 1, "Reviewed real person is present");
        assert.deepEqual(
          await card
            .locator(".person-attributes summary")
            .evaluateAll((items) =>
              items.map((item) => item.getAttribute("aria-label")),
            ),
          entry.attributes.map(indicatorLabel),
          "Each reviewed real person keeps the expected indicators",
        );
      }
      assert.equal(await page.locator(".membership-other").count(), 0);
      for (const card of await page.locator(".person-card").all())
        await checkHeadingOrder(card, "h3");
      assert.deepEqual(
        (
          await accessibility(page)
            .withTags(["wcag2a", "wcag2aa", "wcag21aa"])
            .analyze()
        ).violations,
        [],
      );
      assert(
        await page.evaluate(
          () => document.documentElement.scrollWidth <= innerWidth,
        ),
      );
      await screenshot(page, {
        path: `test-results/person-indicators/actual-${width}.png`,
        fullPage: true,
      });
    }
  }
  await page.setViewportSize({ width: 320, height: 1000 });
  await page.goto(base + "/indicator-review");
  await page.emulateMedia({ forcedColors: "active" });
  await page.locator("h1").hover(); // Move the pointer off the icons.
  assert(
    await page.evaluate(
      () =>
        innerWidth === 320 &&
        matchMedia("(forced-colors:active)").matches &&
        document.documentElement.scrollWidth <= innerWidth,
    ),
    "Forced colors are checked at 320px without sideways scrolling",
  );
  assert.equal(
    await page
      .locator(".indicator-tooltip:visible, .indicator-panel:visible")
      .count(),
    0,
    "No stray help covers the forced-colors page",
  );
  assert.equal(
    await page
      .locator(".membership-possible")
      .evaluate((el) => getComputedStyle(el).borderStyle),
    "solid",
  );
  await screenshot(page, {
    path: "test-results/person-indicators/forced-colors-320.png",
    fullPage: true,
  });
  console.log(
    "Person indicators: card/profile reading and visual order, desktop/mobile/320px, axe, accessible names and forced colors passed",
  );
} catch (error) {
  await failureScreenshots(browser, "test-results/person-indicators");
  throw error;
} finally {
  await browser.close();
}
