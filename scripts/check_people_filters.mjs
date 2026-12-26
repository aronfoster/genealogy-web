import { accessibility, screenshot } from "./browser_checks.mjs";
import { manualListingOnly } from "./check_navigation.mjs";
import assert from "node:assert/strict";

export async function checkPeopleFilters(
  context,
  page,
  base,
  family,
  expected,
) {
  const ready = () =>
    page.waitForFunction(() => {
      const list = document.querySelector("[data-listing]");
      return (
        list &&
        !list.querySelector("[data-listing-controls]").hidden &&
        !list.classList.contains("listing-restoring") &&
        !document.documentElement.classList.contains("family-revalidating")
      );
    });
  const goto = async (path) => {
    await page.goto("about:blank");
    await page.goto(base + path);
    await ready();
  };
  const count = (n) =>
    page.waitForFunction(
      (n) => document.querySelectorAll(".cards > article").length === n,
      n,
    );
  const combined = "/people?q=member&scope=tree_possible&sort=name_desc";
  const candidates = family ? 2 : 1;
  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 844 });
    await goto("/people?" + new URLSearchParams({ q: expected.treeQuery }));
    assert.equal(await page.locator("#scope").inputValue(), "tree");
    assert.equal(
      await page
        .locator(`.cards a[href="/people/${expected.treePerson}"]`)
        .count(),
      1,
    );
    await page.locator("#q").fill(expected.otherQuery);
    await page.getByRole("button", { name: "Search", exact: true }).click();
    await page.waitForURL(
      (url) => url.searchParams.get("q") === expected.otherQuery,
    );
    await ready();
    await count(0);
    assert.equal(
      await page.locator('#scope option[value="other"]').textContent(),
      "Other people in records (1)",
    );
    await page.locator("#q").press("Tab");
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("Tab");
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("Tab");
    await page.keyboard.press("Enter");
    await page.waitForURL(
      (url) => url.searchParams.get("scope") === "tree_possible",
    );
    await ready();
    await count(0);
    assert.equal(await page.locator("#sort").inputValue(), "name_desc");
    await page.locator("#q").fill("member");
    await page.getByRole("button", { name: "Search", exact: true }).click();
    await page.waitForURL(base + combined);
    await ready();
    await count(25);
    assert.equal(
      await page.locator('#scope option[value="possible"]').textContent(),
      `Possible connections only (${candidates})`,
    );
    assert.equal(
      await page.locator(".cards .badge.alternatives").count(),
      candidates,
    );
    const card = await page.locator(".cards article").first().ariaSnapshot();
    assert.equal(card.match(/Possible family connection/g)?.length, 1);
    assert.deepEqual((await accessibility(page).analyze()).violations, []);
    assert.equal(
      await page.locator(".cards h3 a").first().innerText(),
      `Workshop member 0${87 + candidates}`,
    );
    assert.match(
      await page.locator("[data-listing-status]").innerText(),
      new RegExp(`Showing 25 of ${81 + candidates} people`),
    );
    assert(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    );
    await page.locator("#q").fill(expected.otherQuery);
    await page.locator("#scope").selectOption("all");
    await page.getByRole("button", { name: "Search", exact: true }).click();
    await page.waitForURL((url) => url.searchParams.get("scope") === "all");
    await ready();
    assert.equal(await page.locator("#sort").inputValue(), "name_desc");
    assert.equal(
      await page
        .locator(`.cards a[href="/people/${expected.otherPerson}"]`)
        .count(),
      1,
    );
    await screenshot(page, {
      path: `test-results/web/people-filters-${family ? "family" : "public"}-${width}.png`,
      fullPage: true,
    });
    await page.locator("[data-clear-filters]").click();
    await page.waitForURL(base + "/people");
    await ready();
    assert.equal(await page.locator("#scope").inputValue(), "tree");
    assert.equal(await page.locator("#sort").inputValue(), "name_asc");
    assert.equal(await page.locator("#q").inputValue(), "");
  }
  await page.setViewportSize({ width: 1280, height: 844 });
  await goto(combined);
  await manualListingOnly(page);
  // Wrong ordering in an otherwise valid response must not advance the offset.
  await page.route(
    "**/people?*offset=25*",
    async (route) => {
      const response = await route.fetch();
      const body = (await response.text()).replace(
        'data-listing-sort="name_desc"',
        'data-listing-sort="name_asc"',
      );
      await route.fulfill({ response, body });
    },
    { times: 1 },
  );
  await page.locator("[data-load-more]").click();
  await page.getByRole("button", { name: "Retry loading" }).waitFor();
  await count(25);
  await page.locator("[data-load-more]").click();
  await count(50);
  const orderedNames = await page.locator(".cards h3 a").allTextContents();
  assert.equal(new Set(orderedNames).size, 50);
  assert.deepEqual(orderedNames, [...orderedNames].sort().reverse());
  const profile = page.locator(".cards > article").nth(30).locator("h3 a");
  const profileUrl = base + (await profile.getAttribute("href"));
  await profile.click();
  // click() waits for commit, not for the destination's load lifecycle.
  await page.waitForURL(profileUrl);
  await page.goBack();
  await page.waitForURL(base + combined);
  await ready();
  await count(50);
  assert.equal(await page.locator("#scope").inputValue(), "tree_possible");
  assert.equal(await page.locator("#sort").inputValue(), "name_desc");
  assert.deepEqual(
    await page.locator(".cards h3 a").allTextContents(),
    orderedNames,
  );
  // Back from another submitted search must restore the applied controls too.
  await page.locator("#scope").selectOption("possible");
  await page.locator("#sort").selectOption("birth_asc");
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await page.waitForURL(
    base + "/people?q=member&scope=possible&sort=birth_asc",
  );
  await ready();
  await count(candidates);
  await page.goBack();
  await page.waitForURL(base + combined);
  await ready();
  await count(50);
  assert.equal(await page.locator("#scope").inputValue(), "tree_possible");
  assert.equal(await page.locator("#sort").inputValue(), "name_desc");

  // Chromium in CI normally reloads on Back. Also exercise cached form state.
  await page.locator("#q").fill("another search");
  await page.locator("#scope").selectOption("possible");
  await page.locator("#sort").selectOption("birth_asc");
  await page.evaluate(() =>
    window.dispatchEvent(
      new PageTransitionEvent("pageshow", { persisted: true }),
    ),
  );
  await ready();
  assert.equal(await page.locator("#q").inputValue(), "member");
  assert.equal(await page.locator("#scope").inputValue(), "tree_possible");
  assert.equal(await page.locator("#sort").inputValue(), "name_desc");

  // An old All-people batch must not append after changing to Family tree.
  await goto("/people?scope=all");
  await manualListingOnly(page);
  let release;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  await page.route("**/people?*offset=25*", async (route) => {
    const response = await route.fetch();
    await gate;
    await route.fulfill({ response }).catch(() => {});
  });
  const request = page.waitForRequest(
    (r) => r.resourceType() === "fetch" && r.url().includes("offset=25"),
  );
  await page.locator("[data-load-more]").click();
  await request;
  await page.locator("#scope").selectOption("tree");
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await page.waitForURL((url) => url.searchParams.get("scope") === "tree");
  release();
  await ready();
  await page.unroute("**/people?*offset=25*");
  await count(25);
  const expectedIds = (
    await (await context.request.get(base + "/api/people")).json()
  ).people.map((p) => p.id);
  const actual = await page
    .locator(".cards h3 a")
    .evaluateAll((links) => links.map((a) => a.pathname.split("/").at(-1)));
  assert.deepEqual(actual, expectedIds);

  const deep = "/people?scope=tree_possible&sort=death_desc&offset=25";
  await goto(deep);
  await manualListingOnly(page);
  await page.locator("[data-load-more]").click();
  await count(50);
  const deepNames = await page.locator(".cards h3 a").allTextContents();
  const link = page.locator(".cards article").nth(31).locator("h3 a");
  await link.evaluate((a) => a.scrollIntoView({ block: "center" }));
  const scroll = await page.evaluate(() => window.scrollY);
  assert(scroll > 0);
  const destination = base + (await link.getAttribute("href"));
  await link.click();
  await page.waitForURL(destination);
  await page.goBack();
  await page.waitForURL(base + deep);
  await ready();
  await count(50);
  assert.deepEqual(
    await page.locator(".cards h3 a").allTextContents(),
    deepNames,
  );
  assert.match(
    await page.locator("[data-listing-status]").innerText(),
    /Showing 26–75 of/,
  );
  assert(Math.abs((await page.evaluate(() => window.scrollY)) - scroll) <= 2);
  await manualListingOnly(page);
  // A publication restart should refresh counts but leave draft choices alone.
  await page.locator("#scope").selectOption("other");
  const other = page.locator('#scope option[value="other"]');
  const label = await other.textContent();
  await other.evaluate((option) => (option.textContent = "Stale count"));
  await page.route("**/people?*offset=*", async (route) => {
    assert.equal(
      new URL(route.request().url()).searchParams.get("scope"),
      "tree_possible",
    );
    assert.equal(
      new URL(route.request().url()).searchParams.get("sort"),
      "death_desc",
    );
    const response = await route.fetch();
    await route.fulfill({
      response,
      body: (await response.text()).replace(
        /data-listing-token="[^"]+"/,
        `data-listing-token="${family ? "family" : "public"}:${"e".repeat(64)}"`,
      ),
    });
  });
  await page.locator("[data-load-more]").click();
  await page.waitForFunction(() =>
    document
      .querySelector("[data-listing-status]")
      .textContent.includes("archive changed"),
  );
  assert.equal(new URL(page.url()).searchParams.get("scope"), "tree_possible");
  assert.equal(new URL(page.url()).searchParams.get("sort"), "death_desc");
  assert.equal(new URL(page.url()).searchParams.has("offset"), false);
  assert.equal(await other.textContent(), label);
  assert.equal(await page.locator("#scope").inputValue(), "other");
  await count(25);
  await page.unroute("**/people?*offset=*");

  const plain = await context.newPage();
  const session = await context.newCDPSession(plain);
  await session.send("Emulation.setScriptExecutionDisabled", { value: true });
  try {
    await plain.goto(base + combined);
    await plain.getByRole("link", { name: "Next page" }).click();
    await plain.waitForLoadState("domcontentloaded");
    assert.equal(
      new URL(plain.url()).searchParams.get("scope"),
      "tree_possible",
    );
    assert.equal(new URL(plain.url()).searchParams.get("sort"), "name_desc");
    assert.equal(new URL(plain.url()).searchParams.get("q"), "member");
    assert.deepEqual(
      await plain.locator(".cards h3 a").allTextContents(),
      orderedNames.slice(25),
    );
    assert.equal(await plain.locator(".cards > article").count(), 25);
    await plain.getByRole("link", { name: "Previous page" }).click();
    await plain.waitForLoadState("domcontentloaded");
    assert.equal(await plain.locator("#scope").inputValue(), "tree_possible");
    assert.equal(await plain.locator("#sort").inputValue(), "name_desc");
    assert.deepEqual(
      await plain.locator(".cards h3 a").allTextContents(),
      orderedNames.slice(0, 25),
    );
    await plain.locator("#scope").selectOption("other");
    await plain.locator("#q").fill(expected.otherQuery);
    await plain.locator('form[role="search"] button').click();
    await plain.waitForURL((url) => url.searchParams.get("scope") === "other");
    assert.equal(await plain.locator(".cards article").count(), 1);
    await plain.getByRole("link", { name: "Clear search" }).click();
    await plain.waitForURL((url) => !url.searchParams.has("q"));
    assert.equal(await plain.locator("#scope").inputValue(), "other");
    assert.equal(await plain.locator("#sort").inputValue(), "name_desc");
  } finally {
    await plain.close();
  }
  console.log(
    "PASS: People default Family tree, All people, owner examples, Back, late batches, publication restart and no-JS",
  );
}
