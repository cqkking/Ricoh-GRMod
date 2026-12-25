import { readFileSync, existsSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { Engine } from '../src';

const FW_V121 = join(homedir(), 'dev/gr4-workspace/firmware/gr4_v121_fwdc248b.bin');
const FW_V120 = '/mnt/d/Ricoh GR4 firmware Mod/firmware/gr4_v120/fwdc248b.bin';

describe('Zero-Crop 3K (28mm 2x2) movie patch', () => {
  const cases: [string, string][] = [
    ['GR IV 1.21', FW_V121],
    ['GR IV 1.20', FW_V120],
  ].filter(([, path]) => existsSync(path)) as [string, string][];

  it.each(cases)('%s: builds 3K alone, passes selfcheck, reads back, and enforces mutual exclusion with 4K', async (_label, fwPath) => {
    const raw = new Uint8Array(readFileSync(fwPath));
    const eng = await Engine.open(raw);
    const info = eng.info;
    expect(info.features.movie3k).toBe(true);
    expect(info.features.movie4k).toBe(true);

    // 1. Mutual exclusion with movie4k must throw bad-edit
    await expect(eng.buildFirmware([], [], [], { movie3k: true, movie4k: true })).rejects.toThrow(/cannot both be enabled|cannot be combined/i);

    // 2. Build 3K alone + full selfcheck + readback
    const solo = await eng.buildFirmware([], [], [], { movie3k: true });
    expect(Object.values(solo.checks).every((v) => v === true)).toBe(true);
    const soloSummary = await eng.inspect(solo.file);
    expect(soloSummary.movie3k).toBe(true);
    expect(soloSummary.movie4k).toBeUndefined();

    // 3. Build 3K combined with Sensor-Shift Movie SR, Video Phase AF, Movie Exposure, HLG, etc.
    const combo = await eng.buildFirmware([], [], [], {
      movie3k: true,
      movieSr: true,
      videoAf: true,
      hlgPhoto: true,
      batteryPercent: true,
      movieExposure: true,
      hdrGainMap: true,
      directFlash: true,
    });
    expect(Object.values(combo.checks).every((v) => v === true)).toBe(true);
    const comboSummary = await eng.inspect(combo.file);
    expect(comboSummary).toMatchObject({
      movie3k: true,
      movieSr: true,
      videoAf: true,
      hlgPhoto: true,
      batteryPercent: true,
      movieExposure: true,
      hdrGainMap: true,
      directFlash: true,
    });
    expect(comboSummary.movie4k).toBeUndefined();
  }, 60000);
});
