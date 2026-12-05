import { afterEach, describe, expect, it } from 'vitest'

import {
  AUDIO_INPUT_PREF_KEY,
  isArrayMicLabel,
  isVbCableLabel,
  readAudioInputSelection,
  resolveAudioInput,
  toAudioInputDevices,
  writeAudioInputSelection,
  type AudioInputDevice,
} from './audioInput'

const device = (over: Partial<AudioInputDevice>): AudioInputDevice => ({
  deviceId: 'id',
  label: '',
  isVbCable: false,
  isArrayMic: false,
  ...over,
})

describe('isArrayMicLabel', () => {
  it('recognises the XVF3800 on both its capture and render endpoints', () => {
    expect(isArrayMicLabel('Echo Cancelling Speakerphone (reSpeaker Flex XVF3800 C16K6Ch)')).toBe(true)
    expect(isArrayMicLabel('Microphone (3- USB Microphone)')).toBe(false)
    expect(isArrayMicLabel('CABLE Output (VB-Audio Virtual Cable)')).toBe(false)
  })
})

describe('isVbCableLabel', () => {
  it('matches the ways the VB-Audio driver names its capture endpoint', () => {
    for (const label of [
      'CABLE Output (VB-Audio Virtual Cable)',
      'CABLE-A Output (VB-Audio Cable A)',
      'VB-Audio Virtual Cable',
      'VB-CABLE',
      'vb cable',
    ]) {
      expect(isVbCableLabel(label)).toBe(true)
    }
  })

  it('does not match a real microphone', () => {
    for (const label of ['Microphone Array (Realtek)', 'Blue Yeti', 'Default - Headset', '']) {
      expect(isVbCableLabel(label)).toBe(false)
    }
  })
})

describe('toAudioInputDevices', () => {
  it('keeps audio inputs only, de-duplicates by id, and flags VB-CABLE', () => {
    const raw = [
      { kind: 'audioinput', deviceId: 'mic', label: 'Microphone Array', groupId: 'g1' },
      { kind: 'audiooutput', deviceId: 'spk', label: 'Speakers', groupId: 'g1' },
      { kind: 'audioinput', deviceId: 'cable', label: 'CABLE Output (VB-Audio Virtual Cable)', groupId: 'g2' },
      { kind: 'audioinput', deviceId: 'cable', label: 'CABLE Output (VB-Audio Virtual Cable)', groupId: 'g2' },
      { kind: 'videoinput', deviceId: 'cam', label: 'Webcam', groupId: 'g3' },
      { kind: 'audioinput', deviceId: '', label: '', groupId: '' },
    ] as unknown as MediaDeviceInfo[]

    const inputs = toAudioInputDevices(raw)

    expect(inputs).toEqual([
      { deviceId: 'mic', label: 'Microphone Array', isVbCable: false, isArrayMic: false },
      { deviceId: 'cable', label: 'CABLE Output (VB-Audio Virtual Cable)', isVbCable: true, isArrayMic: false },
    ])
  })
})

describe('readAudioInputSelection / writeAudioInputSelection', () => {
  afterEach(() => localStorage.clear())

  it('defaults to auto when unset', () => {
    expect(readAudioInputSelection()).toEqual({ mode: 'auto' })
  })

  it('round-trips an explicit device', () => {
    writeAudioInputSelection({ mode: 'device', deviceId: 'cable', label: 'CABLE Output' })
    expect(readAudioInputSelection()).toEqual({ mode: 'device', deviceId: 'cable', label: 'CABLE Output' })
  })

  it('round-trips auto', () => {
    writeAudioInputSelection({ mode: 'device', deviceId: 'x', label: 'y' })
    writeAudioInputSelection({ mode: 'auto' })
    expect(localStorage.getItem(AUDIO_INPUT_PREF_KEY)).toBe('auto')
    expect(readAudioInputSelection()).toEqual({ mode: 'auto' })
  })

  it('falls back to auto on malformed storage', () => {
    localStorage.setItem(AUDIO_INPUT_PREF_KEY, '{not json')
    expect(readAudioInputSelection()).toEqual({ mode: 'auto' })
    localStorage.setItem(AUDIO_INPUT_PREF_KEY, '{"label":"no id"}')
    expect(readAudioInputSelection()).toEqual({ mode: 'auto' })
  })
})

describe('resolveAudioInput', () => {
  const mic = device({ deviceId: 'mic', label: 'Microphone Array' })
  const cable = device({ deviceId: 'cable', label: 'CABLE Output (VB-Audio Virtual Cable)', isVbCable: true })

  const array = device({ deviceId: 'xvf', label: 'Echo Cancelling Speakerphone (reSpeaker Flex XVF3800 C16K6Ch)', isArrayMic: true })

  it('auto prefers the XVF3800 array, requested strictly (Edge ignores an ideal deviceId)', () => {
    expect(resolveAudioInput({ mode: 'auto' }, [mic, cable, array])).toMatchObject({
      deviceId: 'xvf',
      strict: true,
      reason: 'auto-array-mic',
    })
  })

  it("auto skips Chromium's alias entries, which carry the array's label", () => {
    // Enumeration order seen on the kiosk after the 2026-12-05 reflash: the
    // "communications" alias (labelled with the array) came first, and Edge bound
    // it to the Windows default — a VB-CABLE.
    const communications = device({
      deviceId: 'communications',
      label: 'Communications - Echo Cancelling Speakerphone (reSpeaker XVF3800 4-Mic Array)',
      isArrayMic: true,
    })
    const defaultCable = device({ deviceId: 'default', label: 'Default - CABLE Output (VB-Audio Virtual Cable)', isVbCable: true })
    const realArray = device({ deviceId: 'xvf2', label: 'Echo Cancelling Speakerphone (reSpeaker XVF3800 4-Mic Array)', isArrayMic: true })
    expect(resolveAudioInput({ mode: 'auto' }, [communications, defaultCable, mic, realArray])).toMatchObject({
      deviceId: 'xvf2',
      reason: 'auto-array-mic',
    })
  })

  it('auto steps off a VB-CABLE OS default when the array is absent', () => {
    const defaultCable = device({ deviceId: 'default', label: 'Default - CABLE Output (VB-Audio Virtual Cable)', isVbCable: true })
    expect(resolveAudioInput({ mode: 'auto' }, [defaultCable, cable, mic])).toMatchObject({
      deviceId: 'mic',
      strict: true,
      reason: 'auto-avoid-vb-cable',
    })
  })

  it('auto never picks a VB-CABLE input — without the array it defers to the OS', () => {
    expect(resolveAudioInput({ mode: 'auto' }, [mic, cable])).toMatchObject({
      deviceId: null,
      strict: false,
      reason: 'auto-default',
    })
  })

  it('matches an explicit device by id, strictly', () => {
    expect(resolveAudioInput({ mode: 'device', deviceId: 'cable', label: 'stale' }, [mic, cable])).toMatchObject({
      deviceId: 'cable',
      strict: true,
      reason: 'selected',
    })
  })

  it('falls back to the remembered label when the id has rotated', () => {
    const rotated = device({ deviceId: 'cable-new', label: 'CABLE Output (VB-Audio Virtual Cable)', isVbCable: true })
    expect(
      resolveAudioInput(
        { mode: 'device', deviceId: 'cable-old', label: 'CABLE Output (VB-Audio Virtual Cable)' },
        [mic, rotated],
      ),
    ).toMatchObject({ deviceId: 'cable-new', strict: true, reason: 'selected-by-label' })
  })

  it('still requests a genuinely absent device strictly, so the failure is visible', () => {
    expect(resolveAudioInput({ mode: 'device', deviceId: 'gone', label: 'Unplugged Mic' }, [mic])).toMatchObject({
      deviceId: 'gone',
      strict: true,
      reason: 'selected-missing',
    })
  })
})
