// Ends a browser test's driver only once its browser has exited, so no Chrome is still writing to the profile when
// the test removes it. A browser that ignores the polite stop for 5 seconds is killed; after 10 the driver gives up.
// Usage: const {stop, fail} = require("./browser_stop")(browser); stop(0) on success, fail(message) on failure.
module.exports = browser => {
  let stopping = false;
  const stop = code => {
    if (stopping) return;
    stopping = true;
    if (browser.exitCode !== null || browser.signalCode !== null) process.exit(code);
    browser.once("exit", () => process.exit(code));
    browser.kill();
    setTimeout(() => browser.kill("SIGKILL"), 5000);
    setTimeout(() => process.exit(code), 10000);
  };
  const fail = message => { if (!stopping) console.error(message); stop(1); };
  return {stop, fail};
};
