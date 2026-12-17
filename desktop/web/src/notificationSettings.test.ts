import { afterEach, describe, expect, it } from "vitest";
import {
  DEFAULT_NOTIFICATION_PREFS,
  loadNotificationPrefs,
  normalizeNotificationPrefs,
  saveNotificationPrefs,
} from "./notificationSettings";

const store = new Map<string, string>();
const memoryStorage = {
  getItem: (key: string) => store.get(key) ?? null,
  setItem: (key: string, value: string) => {
    store.set(key, value);
  },
  removeItem: (key: string) => {
    store.delete(key);
  },
  clear: () => store.clear(),
};

afterEach(() => {
  delete window.personalAgent;
  store.clear();
});

function installStorage() {
  Object.defineProperty(window, "localStorage", {
    configurable: true,
    value: memoryStorage,
  });
}

describe("system notification settings", () => {
  it("defaults to enabled with quiet hours 23:00–08:00", () => {
    expect(DEFAULT_NOTIFICATION_PREFS).toEqual({
      enabled: true,
      quietStart: "23:00",
      quietEnd: "08:00",
    });
    expect(loadNotificationPrefs()).toEqual(DEFAULT_NOTIFICATION_PREFS);
  });

  it("normalizes invalid values back to defaults", () => {
    expect(normalizeNotificationPrefs(null)).toEqual(DEFAULT_NOTIFICATION_PREFS);
    expect(
      normalizeNotificationPrefs({ enabled: false, quietStart: "99:00", quietEnd: "bad" }),
    ).toEqual({ enabled: false, quietStart: "23:00", quietEnd: "08:00" });
  });

  it("uses the Electron preload bridge when available", () => {
    const saved: unknown[] = [];
    window.personalAgent = {
      getConnection: () => ({ port: 8765, token: "tk" }),
      getNotificationPrefs: () => ({ enabled: false, quietStart: "22:00", quietEnd: "07:00" }),
      setNotificationPrefs: (prefs) => {
        saved.push(prefs);
        return prefs;
      },
    };
    expect(loadNotificationPrefs()).toEqual({
      enabled: false,
      quietStart: "22:00",
      quietEnd: "07:00",
    });
    expect(saveNotificationPrefs({ enabled: true, quietStart: "23:30", quietEnd: "08:30" })).toEqual(
      { enabled: true, quietStart: "23:30", quietEnd: "08:30" },
    );
    expect(saved).toEqual([{ enabled: true, quietStart: "23:30", quietEnd: "08:30" }]);
  });

  it("falls back to localStorage outside Electron", () => {
    installStorage();
    const saved = saveNotificationPrefs({ enabled: false, quietStart: "01:00", quietEnd: "06:00" });
    expect(saved).toEqual({ enabled: false, quietStart: "01:00", quietEnd: "06:00" });
    expect(loadNotificationPrefs()).toEqual(saved);
  });
});
