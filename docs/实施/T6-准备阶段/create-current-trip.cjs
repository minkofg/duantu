// Exercise the real local-planning form, then verify the retained workbench.
module.exports = async function createCurrentTrip(page, { base, tripDate, route, originCode, interest, reservations }) {
  await page.goto(base + '/planning/plan/');
  const manual = page.locator('form[data-planner-form]');
  await manual.locator('[name=trip_date]').fill(tripDate);
  await manual.locator('[name=origin_code]').selectOption(originCode);
  await manual.locator('[name=depart]').fill('09:00:00');
  await manual.locator('[name=deadline]').fill('18:00:00');
  await manual.locator('[name=budget_yuan]').fill('100');
  for (const field of await manual.locator('[name=candidate_codes]:checked').all()) await field.uncheck();
  for (const code of route) {
    await manual.locator('[name=candidate_codes][value="' + code + '"]').check();
    await manual.locator('[name=must_visit_codes][value="' + code + '"]').check();
  }
  for (const code of reservations) {
    await manual.locator('[name=reservation_codes][value="' + code + '"]').check();
  }
  const preferences = manual.locator('[name=interest_tags][value="' + interest + '"]');
  await preferences.evaluate(field => {
    for (let parent = field.parentElement; parent; parent = parent.parentElement) {
      if (parent.tagName === 'DETAILS') parent.open = true;
    }
  });
  await preferences.check();
  await Promise.all([
    page.waitForNavigation(),
    manual.getByRole('button', {name: '确认要求并生成路线', exact: false}).click(),
  ]);
  const match = new URL(page.url()).pathname.match(/\/plan\/(\d+)\/result\//);
  if (!match) throw new Error('Local planner did not create a route preview: ' + page.url());
  const tripUrl = base + '/planning/trips/' + match[1] + '/';
  await page.goto(tripUrl);
  return tripUrl;
};
