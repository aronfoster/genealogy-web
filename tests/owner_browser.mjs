import assert from "node:assert/strict";
import { chromium } from "playwright";
import binary from "@sparticuz/chromium";
import { accessibility } from "../scripts/browser_checks.mjs";
import { checkBrowserDiagnostics } from "./browser_diagnostics.mjs";

const [owner, reader] = process.argv.slice(2);
const browser = await chromium.launch({
  executablePath: await binary.executablePath(),
  args: binary.args.filter(
    (a) =>
      ![
        "--single-process",
        "--disable-web-security",
        "--allow-running-insecure-content",
        "--disable-site-isolation-trials",
      ].includes(a) && !a.startsWith("--disable-features="),
  ),
});
try {
  const ctx = await browser.newContext({ ignoreHTTPSErrors: true });
  const page = await ctx.newPage();
  const member = await ctx.newPage();
  await member.goto(reader + "/access");
  await member.evaluate(async () => {
    const { csrf } = await (await fetch("/api/access/bootstrap")).json();
    const res = await fetch("/api/access/exchange", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify({ idToken: "synthetic-token" }),
    });
    if (!res.ok) throw Error("reader exchange failed");
  });
  const allowed = () =>
    member.evaluate(
      async () => (await (await fetch("/api/access/status")).json()).allowed,
    );
  assert.equal(await allowed(), false);
  // Exercise the bundled client's email-link completion and forced refresh.
  // The verifier accepts only the refreshed token. Provider traffic is local.
  const email = "steward@example.org";
  const identity = { localId: "demo-owner", email };
  await page.route("https://identitytoolkit.googleapis.com/**", (route) => {
    const endpoint = new URL(route.request().url()).pathname;
    if (endpoint.endsWith("/accounts:signInWithEmailLink")) {
      assert.equal(route.request().postDataJSON().email, email);
      return route.fulfill({
        json: {
          ...identity,
          idToken: "initial-login",
          refreshToken: "workshop-refresh",
          expiresIn: "3600",
        },
      });
    }
    if (endpoint.endsWith("/accounts:lookup"))
      return route.fulfill({
        json: { users: [{ ...identity, emailVerified: true }] },
      });
    return route.abort();
  });
  await page.route("https://securetoken.googleapis.com/**", (route) => {
    assert.equal(
      new URLSearchParams(route.request().postData()).get("refresh_token"),
      "workshop-refresh",
    );
    return route.fulfill({
      json: {
        access_token: "owner-login",
        refresh_token: "workshop-refresh",
        expires_in: "3600",
        user_id: identity.localId,
      },
    });
  });
  await page.goto(owner + "/?apiKey=demo&mode=signIn&oobCode=workshop");
  await page.locator("#email").fill(email);
  await page.getByRole("button", { name: "Complete sign-in" }).click();
  await page.locator("#members button").first().click();
  assert.equal(new URL(page.url()).search, "");
  await page.locator("#detail").waitFor({ state: "visible" });
  assert.match(
    await page.locator("#requests").innerText(),
    /<em>literal markup<\/em>/,
  );
  assert.equal(await page.locator("#requests em").count(), 0);
  assert.deepEqual((await accessibility(page).analyze()).violations, []);
  for (const [action, state, access] of [
    ["Approve access", "approved", true],
    ["Revoke access — blocked until reapproved", "revoked", false],
  ]) {
    await page.locator("#action").selectOption({ label: action });
    await page.locator("#verified").check();
    await page.getByRole("button", { name: "Apply decision" }).click();
    await page.waitForFunction(
      (s) => document.querySelector("#state").textContent.startsWith(s),
      state,
    );
    assert.equal(await allowed(), access);
  }
  assert(
    !(await ctx.cookies(reader)).some((c) => c.name.startsWith("__Host-owner")),
  );
  assert(
    !(await ctx.cookies(owner)).some((c) => c.name.startsWith("__Host-family")),
  );
  const readerStatus = reader + "/api/access/status";
  // The owner page's connect-src can block the browser before the reader sees
  // a request. Probe the same endpoint with this session and the owner origin.
  const denied = await ctx.request.get(readerStatus, {
    headers: { Origin: owner },
    maxRedirects: 0,
  });
  assert.equal(denied.status(), 403);
  assert.equal(denied.headers()["access-control-allow-origin"], undefined);
  assert.equal(
    await page.evaluate(async (url) => {
      try {
        await fetch(url, { credentials: "include" });
        return true;
      } catch {
        return false;
      }
    }, readerStatus),
    false,
  );
  await page.setViewportSize({ width: 390, height: 844 });
  assert.deepEqual((await accessibility(page).analyze()).violations, []);
  await page.getByRole("button", { name: "Sign out", exact: true }).click();
  await page.locator("#signin").waitFor({ state: "visible" });
  assert.equal(await page.locator("#requests").textContent(), "");
  assert.equal(await page.evaluate(() => localStorage.length), 0);
  await checkBrowserDiagnostics(page, browser, owner, reader);
} finally {
  await browser.close();
}
