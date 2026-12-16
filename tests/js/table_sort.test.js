const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

test('invoice header sorts through the filter form and keeps page size', () => {
  const inputs = new Map();
  const handlers = {};
  let submissions = 0;
  const form = {
    querySelector(selector) {
      const name = selector.match(/name="([^"]+)"/)[1];
      return inputs.get(name) || null;
    },
    appendChild(input) {
      inputs.set(input.name, input);
    },
    requestSubmit() {
      submissions += 1;
    },
  };
  const page = { querySelector: () => form };
  const button = {
    getAttribute: () => 'balance_due',
    closest: () => page,
  };
  const document = {
    readyState: 'complete',
    querySelectorAll: () => [form],
    createElement: () => ({}),
    addEventListener: (name, handler) => { handlers[name] = handler; },
  };
  const source = fs.readFileSync(
    path.join(__dirname, '../../static/js/table-sort.js'), 'utf8',
  );
  vm.runInNewContext(source, {
    document,
    window: { location: { search: '?search=invoice&limit=25' } },
    URLSearchParams,
  });

  assert.equal(inputs.get('limit').value, '25');
  handlers.click({ target: { closest: () => button } });
  assert.equal(inputs.get('sort').value, 'balance_due');
  assert.equal(inputs.get('sort_dir').value, 'asc');
  handlers.click({ target: { closest: () => button } });
  assert.equal(inputs.get('sort_dir').value, 'desc');
  assert.equal(submissions, 2);
});
