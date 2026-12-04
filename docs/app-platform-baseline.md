# Equimetrics SPRO app platform: baseline

A starting brief for a **new iOS app and its own backend**, separate from the VPro app and VPro
platform. It describes the system that exists today, the data the sensors produce (exact formats),
and a proposed shape for the new product: users, organisations, security, data model and AWS
architecture. Written 2026-12-04 from the firmware repository
`shaycurtis/equi-spro-hardware-vpro-functionality` (`main`).

**Status of this document:** sections 1-4 describe what exists and is verified on hardware.
Sections 5-9 are a **proposal** to be confirmed while planning. Where something still needs checking,
it says so.

---

## 1. The system in one picture

```
 Horse-worn SPRO sensor (ESP32-S3)                                   iOS app (new)
 ECG, IMU, temps, battery, RFID tag                                 sign-in, orgs, horses,
   |                     |                         |                live + history, setup
   | BLE advert          | BLE connection          | Wi-Fi, only          |
   | every 60 s          | (phone, on demand)      | while charging       | HTTPS / GraphQL
   v                     v                         v                      v
 MOKO GW8 gateways     the iOS app: live ECG,     AWS IoT Core (MQTT,   new backend
 (barn, scan only) --> heart rate, recordings,    per-device X.509)     (Cognito, API,
   MQTT/TLS, X.509     Wi-Fi provisioning         settings, OTA,        DynamoDB, S3)
        |                                         uploads (to move)          ^
        v                                                                    |
 AWS IoT Core --> rule --> ingest Lambda (decode, decrypt, dedupe) ----------+
                           (today: postBleData -> VPro API; new: -> own tables)
```

Two independent data paths from the sensor:

1. **Live, every 60 s, through gateways:** a small BLE advert that any listen-only gateway forwards.
   This is how readings reach the cloud while the horse is in the barn.
2. **Bulk, while charging, over Wi-Fi:** recordings (EDF+ files), charging reports, settings, firmware
   updates. The sensor connects to Wi-Fi only on USB power.

A phone can also connect **directly** over BLE for live ECG and app-started recordings. This doesn't
need a gateway.

---

## 2. The sensor

| Item | Detail |
|---|---|
| Board | SPRO PCBA, ESP32-S3-WROOM-1-N16R8 (16 MB flash, 8 MB PSRAM), secure boot + flash encryption |
| ECG | MAX30001, one lead (electrodes on the 9-pin magnetic connector), 256 or 512 samples/s, on-chip R-to-R beat detector |
| Motion | LSM6DSOX accel + gyro (pedometer, horse position), LIS2MDL magnetometer |
| Environment | SHTC3 board temperature + humidity; optional **DS18B20 probe** on the connector (horse temperature) |
| Other | MAX17048 fuel gauge, PCF85063A RTC, RFID reader (ISO 11784 FDX-B horse chip), microSD, 2 RGB LEDs, vibration motor, GNSS (parked) |
| Battery | ~1500 mAh; ~12-14 mA average without SD logging (about 4.5-5 days), ~28 mA with ECG + IMU logging |
| Radio | BLE 5 (legacy adverts, +15 dBm today, +20 dBm certified and allowed), Wi-Fi 2.4 GHz |

**User flow on the device:**
1. Power on (hold button).
2. Both LEDs blink green: scan the horse's chip. A buzz confirms the read.
3. A **session** starts (the scan button skips the tag, and the chip is then "Unknown").
4. Readings every 60 s.
5. Plugging in USB ends the session. While charging, it syncs over Wi-Fi.

Wi-Fi is provisioned with Espressif's official provisioning (currently the "ESP BLE/SoftAP
Provisioning" apps; the new app can embed Espressif's **ESPProvision** iOS library instead).

---

## 3. Identifiers (get these right first)

| ID | Format | Example | Notes |
|---|---|---|---|
| **Device ID** | 16 hex chars, EUI-64: Wi-Fi MAC OUI + `FFFE` + 6-digit SPro ID | `50787DFFFE15B0B4` | The primary key for a sensor. The 6-digit part (`15B0B4`) is the short ID printed on and stored in the device. Boards so far: `50787DFFFE15B0B4`, `CCBA97FFFE236B2C`, `DCB4D9FFFE0840E8` |
| Short device ID | 6 hex (24 bit) | `15B0B4` | This is what the 60 s advert carries. The cloud rebuilds the full ID from the advert's BLE MAC (OUI) + `FFFE` + short ID |
| BLE name | `EQUI_<device ID>` | `EQUI_50787DFFFE15B0B4` | Seen by phones |
| **Session ID** | Unix time in **ms** when the session started (uint64) | `1794348200000` | Bit 52 set = random ID, because the clock wasn't set; treat that as "start time unknown". One session = one horse fitting, from tag scan to USB plug-in |
| Session tag | low byte of the session ID | `0x40` | In every advert, to tie a reading to the session announced in the identity |
| **Horse chip** | 15-digit ISO 11784 string (country 3 + national 12) | `999012345678436` | Packed on air as `country << 38 \| national` (6 bytes); 0 = no tag ("Unknown") |
| Recording ID | Unix ms when an app-started ECG recording began | `1794351430000` | Names the EDF file |
| Gateway ID | MOKO: its MAC (12 hex); AWS thing `equi-gw-moko-<mac>` | | One AWS IoT thing per gateway |
| AWS thing (sensor) | `equi-sensor-<device ID>` | `equi-sensor-DCB4D9FFFE0840E8` | Created by fleet provisioning the first time the sensor charges on Wi-Fi |

Timestamps: everything is UTC, in Unix **milliseconds**. A reading's time is the **gateway's receive time**
of the burst's first advert. The device doesn't send a time in each reading.

---

## 4. Data the sensor produces today (exact)

### 4.1 The 60 s reading (BLE advert, "v6")

Sent as a legacy BLE advert, about 20 copies over 2 s every 60 s (gateways typically hear about 18),
on 3 channels. Manufacturer-specific data, company ID `0xFFFF` (test ID; get an Equimetrics SIG
company ID for production). 23 bytes after the company ID, little-endian:

| Offset | Bytes | Field | Unit / meaning | "Not available" |
|---|---|---|---|---|
| 0 | 1 | magic | `0xE9` | |
| 1 | 1 | version | `6` | |
| 2 | 3 | device ID (short) | big-endian, reads as `15B0B4` | |
| 5 | 1 | session tag | low byte of the session ID | |
| 6 | 1 | seq | +1 per reading; **dedupe on (device, session tag, seq)** | |
| 7 | 1 | flags | bit0 USB, bit1 charging, bit2 charge full, bit3 charger fault, bit4 RTC valid, bit5 RFID scan running, bit6 "no trusted gateway" (development only) | |
| 8 | 2 | battery | 1/256 % | `0xFFFF` |
| 10 | 2 | battery voltage | mV | `0` |
| 12 | 2 | board temperature | int16, 0.01 °C | `0x7FFF` |
| 14 | 1 | humidity | 0.5 %RH steps | `0xFF` |
| 15 | 4 | steps | since the **previous** reading | `0xFFFFFFFF` |
| 19 | 1 | heart rate | bpm, median over the last 60 s | `0` = no beats |
| 20 | 1 | position | bits 0-2: position now; bits 3-7: positions held since the last reading | `0` = unknown |
| 21 | 2 | horse temperature | int16, 0.01 °C, **DS18B20 probe** | `0x7FFF` = no probe |
| | | 1 byte spare | reserved (respiration or health stats) | |

The probe field was added to v6 without a version change, so older decoders that read 21 bytes still
work. Firmware without it sends 21 bytes.

**Positions** (the VPro numbering): `0 unknown, 1 lateral, 2 sternal, 3 rolling, 4 standing, 5 moving`.
The "held" bits: bit 3 lateral, bit 4 sternal, bit 5 rolling, bit 6 standing, bit 7 moving.

**Known data-quality caveats** (show these honestly in the app):
- Heart rate with **unattached electrodes** reads about 130 bpm of noise. A stationary device (in a
  saddle-pad holster, not on a horse) can produce a regular artefact near **30 bpm**. There's no
  lead-off detection yet; an "on-horse" gate (motion + rhythm) is planned.
- Respiration isn't measured yet. The current backend sends a **placeholder** (heart rate ÷ 3). Study
  results: breathing from the accelerometer, RSA and QRS amplitude, combined two-of-three, gives a
  rate in about 81 % of resting minutes.
- Horse position angles are not yet tuned on a horse.
- Readings are lost when no gateway hears the device. There's no store-and-forward; the SD card
  holds the detail.

### 4.2 Session identity (BLE scan response, encrypted)

Sent only to gateways that scan **actively** (the MOKO does). 27 bytes after the company ID:

| Offset | Bytes | Field |
|---|---|---|
| 0 | 1 | magic `0xE9` |
| 1 | 1 | type `0x83` (identity v3) |
| 2 | 3 | device ID (short, clear) |
| 5 | 4 | nonce (random, clear) |
| 9 | 14 | ciphertext: session ID (8, LE) + horse chip (6, LE, packed) |
| 23 | 4 | CCM tag |

AES-128-CCM with the **fleet key** (16 bytes, never in an app or a gateway; only the cloud decoder has
it, from AWS Secrets Manager). CCM nonce = device ID (3) + nonce (4); AAD = bytes 0-8. The decoder
is `gateway/equi_protocol.py` (used by the PC gateway and the Lambda).

### 4.3 What the ingest produces today (one record per reading)

`cloud/post_ble_data/post_ble_data.py` decodes the gateway message, dedupes within a message, decrypts
the identity, and posts VPro's measurement shape:

```json
{
  "deviceId": "50787DFFFE15B0B4", "timestamp": 1794348260000,
  "sessionId": 1794348200000, "horseId": "999012345678436",
  "gatewayId": "<gateway>", "signalStrength": "high|medium|low",
  "batteryLevel": 87, "temperature": 23.48, "steps": 12,
  "heartRate": 34, "respiration": 11,              // respiration = placeholder (HR / 3)
  "horseTemperature": 37.61,                        // probe, else board temperature (placeholder)
  "position": "standing", "positionsSeen": ["lateral"],
  "status": "Connected|Charging|Disconnected"
}
```

For the new backend, store the **decoded values with units and nulls**, not this VPro shape: `null` for
"not available", the probe temperature separately from the board temperature, and the raw flags. Keep
the advert hex for re-decoding later.

### 4.4 Gateway message (MOKO GW8, JSON raw)

```json
{"msg_id": 3070, "device_info": {"mac": "<gateway mac>"},
 "data": [{"timestamp": 1794348260123, "timezone": 0, "type_code": ..., "rssi": -71,
           "scan_count": 3, "connectable": 1, "mac": "D4F98D0A1B2C",
           "raw_data": "<advert hex + scan response hex>"}]}
```

Set-up: active scan, "combine ADV and scan response", 1M PHY legacy, filter on the raw-data regex
`[fF]{6}[eE]9`, duplicates "same MAC + raw data", upload interval 10 s, TLS + X.509 to IoT Core,
topic `equimetrics/ble/<thing>/adv`. See `MOKO_GATEWAY_PLAN.md`. **Dedupe across messages and across
gateways in the cloud** (DynamoDB, keyed by device + session tag + seq), because one burst can straddle
two uploads or be heard by two gateways.

### 4.5 Charging report (sent while on USB, every 10 min, today to the VPro API)

```json
{"deviceId": "50787DFFFE15B0B4", "sessionId": 1794764371000, "timeStamp": 1794764371000,
 "device": {"hwVersion": "SPRO-PCBA", "fwVersion": "0.1.0", "lastUpdate": "2026-11-10T18:50:41Z",
            "batteryLevel": 98, "temperature": 23.43, "humidity": 48,
            "chargerStatus": "Charging|ChargingComplete"},
 "wifi": {"ssid": "ApartmentWIFI", "fileProgress": []}}
```

### 4.6 Recordings (EDF+ files, uploaded while charging)

- Names: `ecg_<device ID>_<chip|Unknown>_<session or recording ms>.edf`, and `imu_…` likewise, in
  `/sessions/<session>/` on the SD card. They're deleted from the card after a successful upload.
- **EDF+C**, as the VPro firmware writes it (edflib layout): patient field `<chip|Unknown> X X X`,
  plus an `EDF Annotations` signal whose time-keeping annotations give exact record onsets.
- ECG: 0.5 s records, int16, 0.381 µV/LSB, **mV**, 256 Hz (default) or 512 Hz. About 0.5 KB/s at
  256 Hz: a 5 min app recording is about 150 KB; a full day of continuous ECG is about 44 MB.
- IMU: accel (g) + gyro (dps) at 104/416 Hz, magnetometer (µT) at 104 Hz, raw sensor axes. About
  1.9 KB/s at 104 Hz, roughly 7 MB an hour.
- Continuous SD logging is **off by default** (it doubles battery drain). App-started recordings
  always write a file.
- Today's upload is VPro's: `POST api/v2/ecg/prepare` → PUT to a pre-signed URL → `POST …/process`.
  The new backend replaces this, for example with S3 pre-signed URLs issued to the device under its
  IoT identity.

### 4.7 Live data over BLE (phone ↔ sensor, no gateway)

The sensor exposes VPro-compatible GATT services (see
`equi-sensordevice-vpro/components/telemetry/live_service.h`). All of them need an **encrypted, bonded**
link. The passkey is fixed at `111111` for development; per-device passkeys are a production to-do.

| Service | UUID | Content |
|---|---|---|
| Raw ECG | `18a6e117-39f1-4bc2-975c-ff2015f7d6ef` / data `c2dc2fc5-4100-4421-82bc-2751eb1ea34a` | Notify; up to 10 samples per notification at 256 sps, 16 bytes each: int64 Unix ms, int32 ECG raw (0.0954 µV/LSB at gain 80), uint8 status, pad, uint16 RR interval in ms (on the beat sample) |
| Heart Rate | `0x180D` / `0x2A37` | Standard, 1 Hz |
| ECG control | `0df7cc6e-5089-11ee-be56-0242ac120002` | Commands `start` / `stop` / `discard`, duration (s), recording ID (uint64), status string, total duration |
| Respiration | `46741235-185f-442e-8c3d-b18480147692` | Defined, not sent yet |

A new app can use these as they are, then later move to its own services, versioned alongside the
firmware.

### 4.8 Device settings (AWS IoT Device Shadow `config`)

```json
{"version": 1, "ecg": {"log": false, "rate_hz": 256}, "imu": {"log": false, "rate_hz": 104},
 "gnss": {"log": false}, "debug": {"live_log": false}}
```

The app (through the backend) writes `desired`; the sensor applies it at its next charging sync and
writes `reported` (settings + `fw`, `hw`, `sd_card`, `reported_at`). Firmware updates use **AWS IoT
Jobs**; the first over-the-air update was verified on `0840E8`.

---

## 5. Users, organisations and security (proposal)

**Requirements:** every user has their own secure login, every user belongs to an organisation
(a yard, a vet practice, a trainer), and admins can invite and remove people.

### 5.1 Sign-in: Amazon Cognito user pool
- Email + password with **email verification**, strong password policy, and **MFA** (TOTP app; at
  least optional, required for admins). Sign in with Apple can be added later. Note: Apple requires
  it if you offer other social logins such as Google.
- The app uses Cognito's hosted flows or the Amplify Swift library; it holds only short-lived
  **ID / access tokens** and a refresh token in the iOS **Keychain**. No API keys or service
  credentials ever ship in the app.
- Forgotten password, account deletion (an App Store requirement) and session revocation are handled
  through Cognito.

### 5.2 Organisations and roles: in your own tables, not only Cognito groups
Cognito groups are global, so model tenancy in the database:

| Entity | Key fields |
|---|---|
| `Organisation` | `orgId`, name, country, plan, createdAt |
| `User` | `userId` (= Cognito `sub`), email, name, createdAt |
| `Membership` | `orgId` + `userId`, **role**, status (invited / active / removed), invitedBy, joinedAt |
| `Invitation` | `inviteId`, orgId, email, role, token (hashed), expiresAt, invitedBy |

Roles (start simple):
- **owner:** everything, including billing and deleting the organisation.
- **admin:** invite or remove people, manage devices and horses.
- **member:** use devices, start sessions and recordings, see the organisation's data.
- **viewer:** read only. Useful for owners, vets and insurers.
- A **time-limited guest share** of one horse (for example for a vet) can come later.

**Invite flow:**
1. An admin enters an email and a role.
2. The backend creates an `Invitation` and sends an email with a link or code (Amazon SES).
3. The invitee signs up or signs in with that email.
4. The backend checks the token and creates the `Membership`.

A user can belong to **several** organisations; the app has an organisation switcher.

### 5.3 Authorisation: enforced on the server, on every request
- The API derives `userId` from the verified token, then checks `Membership(orgId, userId)` and the
  role **before** touching any data. Every data row carries `orgId`. With AppSync, use Cognito auth
  plus per-resolver checks; with API Gateway, use a Cognito authorizer plus checks in the Lambda.
- Devices are **claimed** into an organisation: the app reads the device ID (BLE name `EQUI_…`, or a QR
  label on the device), and an admin claims it. Claiming must fail if the device belongs to another
  organisation; transfer needs a release by the current owner.
- Sensors and gateways never use user credentials. They authenticate to IoT Core with their **own
  X.509 certificates** and only publish to their own topics, as today.

### 5.4 Data protection
- Keep everything in **eu-west-1** (EU data residency; the business is in Ireland). People's data is
  GDPR-relevant: emails, names, and possibly locations later.
- Encryption at rest (DynamoDB, S3, KMS defaults) and in transit (TLS everywhere).
- Audit trail for membership and role changes; data export and deletion per user and per
  organisation.

---

## 6. Proposed data model (core)

| Entity | Key | Main fields |
|---|---|---|
| `Device` | `deviceId` (16 hex) | orgId, label, hwVersion, fwVersion, lastSeen, lastBattery, claimedAt, status |
| `Horse` | `horseId` (internal) | orgId, name, **chip** (15 digits, unique per org), breed, DOB, photo, notes |
| `Session` | `deviceId` + `sessionId` | orgId, horseId (from the chip), startedAt (null if the random bit is set), endedAt, readings count |
| `Reading` | `deviceId#sessionId` + `timestamp` | seq, heartRate, respiration (null), boardTempC, humidity, horseTempC, batteryPct, batteryMv, steps, position, positionsSeen, flags, rssi, gatewayId, rawHex |
| `Recording` | `deviceId` + `recordingId` | orgId, sessionId, horseId, type (ecg/imu), sampleRate, start, end, s3Key, sizeBytes, uploadedAt |
| `Gateway` | `gatewayId` | orgId, site/stable, model, lastSeen, firmware |
| `ChargingEvent` | `deviceId` + `timestamp` | batteryPct, temperature, humidity, chargerStatus, ssid, fw |
| `Organisation`, `User`, `Membership`, `Invitation` | see 5.2 | |

Later: `RRSeries` (beat-to-beat intervals), `EcgStrip` (short strips through the gateways), `Alert`,
`Note`, `Share`.

**Volumes:** 1 reading per minute per active device is 1,440 a day; about 0.5 KB stored each, so
about 0.7 MB per device per day. Recordings dominate storage. Small for DynamoDB and S3 at early
scale.

---

## 7. Proposed AWS architecture (managed services only)

| Part | Service |
|---|---|
| Sign-in | Cognito user pool (+ SES for invite and verification email) |
| App API | **AWS Amplify Gen 2** (AppSync GraphQL + DynamoDB + S3, with a Swift library and real-time subscriptions for live readings), or API Gateway + Lambda |
| Readings, metadata | DynamoDB |
| Recordings | S3 (EDF+), pre-signed URLs |
| Ingest | IoT rule `equimetrics/ble/+/adv` → ingest Lambda (fork of `post_ble_data.py` + `equi_protocol.py`) → DynamoDB. It can also keep feeding VPro during a transition |
| Sensor ↔ cloud | IoT Core: per-device certificates (fleet provisioning), Device Shadow `config`, IoT Jobs for OTA; charging reports over MQTT; uploads through the IoT credentials provider + S3 |
| Secrets | Secrets Manager (fleet key for the ingest decoder) |
| Region | eu-west-1 |

The account already has IoT Core with the sensor and gateway things, the `equimetrics_ble_adv`
rule, postBleData, the fleet-provisioning templates and the claim certificates (kept in the firmware
repo's git-ignored `private/`).

---

## 8. Suggested phases

1. **Backend foundation:** Cognito, organisations and roles, invites, the data model, and the
   forked ingest writing readings (in parallel with VPro).
2. **iOS minimum version (SwiftUI):** sign-in and organisation switcher; add a device (BLE scan,
   claim, Wi-Fi setup with ESPProvision); horses and sessions; live readings (subscription) and
   history charts.
3. **Sensor off the VPro API:** charging reports and uploads to the new backend under the sensor's
   own certificate; the VPro data API key leaves the firmware. Keep it backward compatible: one
   firmware build, settings chosen per device.
4. **Then:**
   - live ECG and app recordings over BLE in the app,
   - RR intervals / HRV in the advert,
   - respiration (two-of-three method),
   - an on-horse heart-rate gate,
   - alerts and sharing with vets.

---

## 9. Open decisions

- **App:** native Swift/SwiftUI, or cross-platform (Flutter or React Native) if Android is likely?
- **Backend language:** TypeScript (Amplify's default) or Python (matches the existing Lambdas)?
- **VPro in parallel:** how long the ingest keeps feeding VPro.
- **Tenancy details:** can a horse or device move between organisations? Should guest or vet access
  be time-limited?
- **Production BLE:** an Equimetrics SIG company ID, per-device passkeys, and whether to keep the
  VPro-compatible live services.

---

## 10. Where to look in the firmware repo

| Topic | File |
|---|---|
| Overall status, behaviour, protocols, gotchas | `README.md` |
| Advert and identity layout (source of truth) | `equi-sensordevice-vpro/components/telemetry/include/telemetry.h` |
| Decoder (Python) | `gateway/equi_protocol.py` |
| Cloud ingest today | `cloud/post_ble_data/post_ble_data.py`, `cloud/README.md` |
| MOKO gateway set-up | `MOKO_GATEWAY_PLAN.md` |
| Live BLE services | `equi-sensordevice-vpro/components/telemetry/live_service.h` |
| Remote settings, OTA | `README.md` ("Remote settings", OTA), `REMOTE_SETTINGS_PLAN.md` |
| Hardware pins and connector | `HARDWARE.md` |
| Respiration study | `tools/resp_study.py` |
