// Run with Playwright installed and its Chromium browser available.
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const { createInterface } = require("node:readline");
const { chromium } = require("playwright");

async function main() {
  const browser = await chromium.launch({ channel: process.env.DOORLOCK_BROWSER || undefined });
  const device = spawn(process.env.DOORLOCK_PYTHON || "python3", ["-B", "-m", "pi.web.browser_fixture"], {
    stdio: ["pipe", "pipe", "inherit"],
  });
  const exit = once(device, "exit");
  const output = createInterface({ input: device.stdout })[Symbol.asyncIterator]();
  const exchange = async (action) => {
    if (action) device.stdin.write(`${action}\n`);
    const { value, done } = await output.next();
    assert.equal(done, false, "mock devices stopped");
    return value;
  };

  try {
    const origin = await exchange();
    const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
    const page = await context.newPage();
    page.setDefaultTimeout(7000);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));

    const matches = (selector, regex) => page.locator(selector).filter({ hasText: regex }).waitFor();
    const waitControl = (id) => page.locator(`#${id}:enabled`).waitFor();
    const take = async (target) => {
      const [operation, rid, actual] = (await exchange("take")).split(" ");
      assert.equal(operation, "SET");
      assert.equal(actual, target);
      return rid;
    };
    const reply = async (rid, target) => assert.equal(await exchange(`reply ${rid} ${target}`), "ok");
    const video = () => page.locator("#camera").waitFor();
    const history = () => page.locator("#history li").allTextContents();
    const frame = (red) => page.waitForFunction((isRed) => {
      const image = document.getElementById("camera");
      if (!image.naturalWidth) return false;
      const canvas = document.createElement("canvas");
      canvas.width = canvas.height = 1;
      const context = canvas.getContext("2d");
      context.drawImage(image, 0, 0, 1, 1);
      const [r, , b] = context.getImageData(0, 0, 1, 1).data;
      return isRed ? r > b + 100 : b > r + 100;
    }, red);

    await page.goto(origin, { waitUntil: "domcontentloaded" });
    await video();
    await waitControl("unlock");
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);
    const bounds = await page.locator("#unlock").boundingBox();
    assert(bounds.y + bounds.height < 844);
    let streamRequests = 0;
    page.on("request", (request) => {
      if (new URL(request.url()).pathname === "/camera.mjpg") streamRequests += 1;
    });
    await frame(true);
    await frame(false);

    await page.route("**/api/commands", async (route) => {
      const response = await route.fetch();
      assert.equal(response.status(), 202);
      await route.abort();
    }, { times: 1 });
    await page.locator("#unlock").click();
    const unlock = await take("UNLOCKED");
    await matches("#result", /Uno 회신 대기 중/);
    assert(await page.locator("#lock").isDisabled());
    await reply(unlock, "UNLOCKED");
    await matches("#result", /조작 성공 · 잠금 해제/);
    await matches("#alerts li", /문 열림.*원격/);
    await waitControl("lock");
    await page.locator("#lock").click();
    await reply(await take("LOCKED"), "LOCKED");
    await matches("#result", /조작 성공 · 잠김/);
    await matches("#alerts li", /문 닫힘.*원격/);
    assert.equal(streamRequests, 0, "serial actions did not reopen the video stream");
    assert.equal(await exchange("keypad"), "ok");
    await matches("#alerts li", /문 열림.*현장 키패드/);

    const saved = await history();
    assert.equal(saved.length, 3);
    assert(saved.every((row) => /\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} KST/.test(row)));
    await page.reload({ waitUntil: "domcontentloaded" });
    await video();
    await matches("#history li", /현장 키패드/);
    assert.deepEqual(await history(), saved);
    assert.equal(await page.locator("#alerts li").count(), 0);

    await waitControl("lock");
    await page.locator("#lock").click();
    await take("LOCKED");
    await page.reload({ waitUntil: "domcontentloaded" });
    await matches("#result", /결과 확인 불가/);
    await matches("#door-state", /현재 상태 확인 불가/);
    assert.equal(await exchange("timeout-sync"), "ok");
    await waitControl("unlock");
    await matches("#result", /결과 확인 불가/);

    await page.locator("#unlock").click();
    await take("UNLOCKED");
    assert.equal(await exchange("disconnect"), "ok");
    await matches("#result", /결과 확인 불가/);
    await matches("#serial-status", /시리얼 연결 확인 필요/);
    assert(await page.locator("#lock").isDisabled());
    await video();
    assert.deepEqual(await history(), saved);
    assert.equal(await exchange("reconnect"), "ok");
    await waitControl("unlock");
    await matches("#door-state", /잠김/);

    assert.equal(await exchange("lock-storage"), "ok");
    assert.equal(await exchange("keypad"), "ok");
    await matches("#serial-status", /기록 저장 확인 필요/);
    await matches("#door-state", /현재 상태 확인 불가/);
    assert(await page.locator("#lock").isDisabled());
    assert.deepEqual(await history(), saved);
    assert.equal(await exchange("unlock-storage"), "ok");
    await waitControl("lock");
    await matches("#door-state", /잠금 해제/);
    assert.equal((await history()).length, saved.length + 1);

    assert.equal(await exchange("pause-video"), "ok");
    await matches("#video-status", /영상 연결 확인 중/);
    assert(await page.locator("#unlock").isEnabled());
    assert.equal(await exchange("resume-video"), "ok");
    await video();

    // End the MJPEG response between two camera polls. Chrome can retain the
    // final frame and emit no error when the HTTP stream ends normally.
    const cameraPolls = [];
    const collectPolls = (response) => {
      if (new URL(response.url()).pathname === "/api/camera") cameraPolls.push(response.json());
    };
    page.on("response", collectPolls);
    await page.waitForResponse((response) => new URL(response.url()).pathname === "/api/camera");
    const reopened = page.waitForRequest((request) => new URL(request.url()).pathname === "/camera.mjpg");
    assert.equal(await exchange("brief-video-loss"), "ok");
    await reopened;
    await video();
    await frame(true);
    await frame(false);
    page.off("response", collectPolls);
    assert((await Promise.all(cameraPolls)).every((poll) => poll.status === "ready"));
    assert.deepEqual(errors, []);
    console.log("Mobile Chromium: MJPEG and quick camera recovery, command response loss, live keypad alert, KST history, pending reload, USB and SQLite recovery passed.");
  } finally {
    await browser.close();
    device.stdin.end();
    const [code] = await exit;
    assert.equal(code, 0);
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
