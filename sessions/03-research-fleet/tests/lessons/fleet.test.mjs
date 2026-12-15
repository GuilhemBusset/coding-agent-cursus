import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { chromium } from '../../../../tools/html-pages/browser.mjs';

const session = fileURLToPath(new URL('../../', import.meta.url));
const url = name => pathToFileURL(session + 'cursus/' + name + '.html').href;

async function openDeck(t, name, slide) {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ offline: true });
  await page.goto(url(name) + '#' + slide);
  return page;
}

test('the tmux walkthrough responds to keys without advancing the deck', async t => {
  const page = await openDeck(t, '01-fleet', 'leave');
  const root = page.locator('#leave [data-stepper]');
  const stage = root.locator('[data-step-stage]');
  const position = () => root.getAttribute('data-step-current');
  await stage.press('ArrowRight');
  assert.equal(await position(), '1');
  await root.locator('[data-step-next]').click();
  assert.equal(await position(), '2');
  assert.ok(await root.locator('[data-step-next]').isDisabled());
  await root.locator('[data-step-reset]').click();
  assert.equal(await position(), '0');
  assert.ok(await root.locator('[data-step-prev]').isDisabled());
  assert.equal(new URL(page.url()).hash, '#leave');
});

test('the route comparison checks both closed tours, excludes ties and rejects duplicate marks', async t => {
  const page = await openDeck(t, '01-fleet', 'replay');
  const points = page.locator('#points');
  const lengths = () => page.locator('#replay .route-title b').allTextContents();
  const result = () => page.locator('#comparison').innerText();
  const initial = await lengths();
  const input = [[2, 5], [5, 5], [4, 2], [1, 2], [7, 1]];
  // Known routes for this instance, including the return to A.
  function distance(order) {
    return order.slice(1).reduce((sum, id, i) => {
      const [x, y] = input[order[i]];
      return sum + Math.hypot(input[id][0] - x, input[id][1] - y);
    }, 0);
  }
  const nearest = distance([0, 1, 2, 3, 4, 0]);
  const shortest = distance([0, 3, 2, 4, 1, 0]);
  await points.fill(JSON.stringify(input));
  await points.press('Enter');
  assert.deepEqual(await lengths(), [nearest.toFixed(2), shortest.toFixed(2)]);
  assert.ok((await result()).includes((100 * (nearest / shortest - 1)).toFixed(2) + '%'));

  await points.fill('[[0,0],[1,0],[2,0],[3,0],[4,0]]');
  await page.locator('#evidence button[type=submit]').click();
  assert.deepEqual(await lengths(), ['8.00', '8.00']);
  await points.fill('[[0,0],[0,1],[1,0],[4,2],[5,3]]');
  await points.press('Enter');
  assert.match(await result(), /tie/i);
  const previous = await lengths();
  await points.fill('[[0,0],[0,1],[1,0],[4,2],[4,2]]');
  await points.press('Enter');
  assert.deepEqual(await lengths(), previous);
  assert.match(await result(), /distinct/i);
  await page.locator('#example').click();
  assert.deepEqual(await lengths(), initial);
});

test('each method needs two valid runs, scored by its longer tour, without mixing in sample data', async t => {
  const page = await openDeck(t, '02-referee', 'decision');
  const cells = page.locator('#measurements input');
  const scores = () => page.locator('#measurements output').allTextContents();
  const verdict = () => page.locator('#recommendation').innerText();
  const example = await scores();
  await cells.nth(0).fill('100');
  assert.deepEqual(await cells.evaluateAll(inputs => inputs.map(input => input.value)), ['100', '', '', '']);
  const missing = await verdict();
  await cells.nth(1).fill('140');
  await cells.nth(2).fill('125');
  await cells.nth(3).fill('120');
  assert.deepEqual(await scores(), ['140', '125']);
  assert.match(await verdict(), /B.*15/);
  await cells.nth(1).fill('105');
  assert.match(await verdict(), /A.*20/);
  await cells.nth(1).fill('125');
  assert.match(await verdict(), /tie/i);
  for (const bad of ['0', '-1', '1,2', 'NaN', '']) {
    await cells.nth(1).fill(bad);
    assert.equal(await verdict(), missing);
  }
  await page.locator('#reset-scores').press('Enter');
  assert.deepEqual(await scores(), example);
  await page.locator('#clear-scores').click();
  assert.equal(await verdict(), missing);
});

for (const name of ['01-fleet', '02-referee']) {
  test(name + ' lets the presenter copy exact commands, including without clipboard access', async t => {
    const browser = await chromium.launch();
    t.after(() => browser.close());
    const page = await browser.newPage({ offline: true });
    await page.addInitScript(() => Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: async text => { window.copied = text; } }, configurable: true
    }));
    await page.goto(url(name));
    const commands = await page.locator('button[data-copy]').evaluateAll(buttons => buttons.map(button => ({
      slide: button.closest('[data-slide]').id, target: button.dataset.copy,
    })));
    assert.ok(commands.length);
    for (const { slide, target } of commands) {
      await page.goto(url(name) + '#' + slide);
      await page.locator('#' + slide + ' details').evaluate(details => { details.open = true; });
      const expected = await page.locator('#' + target).textContent();
      const button = page.locator('[data-copy="' + target + '"]');
      await button.click();
      assert.equal(await page.evaluate(() => window.copied), expected);
    }
    const { target } = commands.at(-1);
    await page.evaluate(() => Object.defineProperty(navigator, 'clipboard', { value: undefined }));
    await page.locator('[data-copy="' + target + '"]').press('Enter');
    assert.equal(await page.evaluate(() => getSelection().toString()), await page.locator('#' + target).textContent());
  });
}
