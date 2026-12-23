(function (win) {
    "use strict";

    // The tablet uses the shared desktop board without the dispatcher's sound controls.
    // Disable the old module before replacing its API if the document has already loaded it.
    if (typeof win.DispatcherSounds?.setEnabled === "function") {
        win.DispatcherSounds.setEnabled(false, false);
    }

    // The desktop module skips initialization when this API is already present.
    // This also covers copies of that module embedded in previously cached pages.
    const silent = () => Promise.resolve(false);
    win.DispatcherSounds = Object.freeze({
        play: silent,
        preload: silent,
        setEnabled: silent,
        isEnabled: () => false,
        storageKey: "dispatcher-sound-enabled-v1",
    });
})(window);
