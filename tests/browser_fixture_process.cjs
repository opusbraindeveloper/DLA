const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');

async function startBrowserFixture(offline) {
  const module = offline ? 'browser_pipe_fixture.py' : 'browser_fixture.py';
  const child = spawn(process.env.PYTHON || 'python3', [path.join(__dirname, module)]);
  const pending = new Map();
  const lines = readline.createInterface({input: child.stdout});
  let stderr = '';
  let nextID = 0;
  const errors = [];
  child.stderr.on('data', chunk => { stderr += chunk; });
  const closed = new Promise(resolve => child.once('close', code => {
    const error = new Error(`Fixture ${code}: ${stderr}`);
    for (const request of pending.values()) request.reject(error);
    pending.clear();
    resolve(code);
  }));
  let config;
  try {
    config = await new Promise((resolve, reject) => {
      lines.once('line', line => {
        try { resolve(JSON.parse(line)); } catch (error) { reject(error); }
      });
      child.once('error', reject);
      closed.then(code => reject(new Error(`Fixture ${code}: ${stderr}`)));
    });
  } catch (error) {
    child.kill();
    await closed;
    throw error;
  }

  if (offline) {
    lines.on('line', line => {
      const result = JSON.parse(line);
      const request = pending.get(result.id);
      pending.delete(result.id);
      request?.resolve(result);
    });
  }

  const dispatch = async (request, url) => {
    const id = nextID++;
    const message = {
      id, method: request.method(), target: url.pathname + url.search,
      headers: await request.allHeaders(), body: (request.postDataBuffer() || Buffer.alloc(0)).toString('base64'),
    };
    const result = await new Promise((resolve, reject) => {
      if (child.exitCode !== null || child.signalCode !== null) {
        reject(new Error(`Fixture stopped: ${stderr}`));
        return;
      }
      pending.set(id, {resolve, reject});
      child.stdin.write(JSON.stringify(message) + '\n', error => {
        if (error) {
          pending.delete(id);
          reject(error);
        }
      });
    });
    return {status: result.status, headers: result.headers, body: Buffer.from(result.body, 'base64')};
  };

  return {
    config,
    errors,
    async attach(page) {
      if (!offline) return;
      await page.route('**/*', async route => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.origin !== config.origin) {
          errors.push('Unexpected origin during offline test: ' + url.origin);
          await route.abort();
          return;
        }
        try {
          await route.fulfill(await dispatch(request, url));
        } catch (error) {
          errors.push(error.message);
          await route.abort();
        }
      });
    },
    async close() {
      if (offline) child.stdin.end();
      else if (child.exitCode === null) fs.writeFileSync(path.join(config.base, 'stop'), 'yes');
      assert.equal(await closed, 0, stderr);
    },
  };
}

module.exports = {startBrowserFixture};
