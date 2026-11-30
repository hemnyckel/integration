/*
 * Hemnyckel door node — PoC
 *
 * A BLE peripheral that hands out a signed, single-use offer to the phone.
 * It has no network and no ability to open anything. See docs/proximity.md.
 *
 * Protocol v1, little-endian:
 *
 *   HELLO   (phone -> node)  u8 version | u8 len | device_id | u8[16] client_nonce
 *   OFFER   (node -> phone)  u8 version | u8[8] door_id | u32 counter | u8[8] epoch
 *                            | u8[16] node_nonce | u8 presence | u32 uptime_ms
 *                            | u8 sig_len | sig (ECDSA P-256, DER)
 *
 *   node_sig covers
 *     SHA256("HKN1-offer" | door_id | counter | epoch | node_nonce | presence)
 *
 * presence: 0 = no, 1 = yes, 0xFF = unknown (no sensor fitted).
 */

#include <Arduino.h>
#include <ArduinoOTA.h>
#include <ESPmDNS.h>
#include <NimBLEDevice.h>
#include <Preferences.h>
#include <WiFi.h>
#include <esp_random.h>
#include <esp_system.h>

#include <mbedtls/bignum.h>
#include <mbedtls/ecdsa.h>
#include <mbedtls/ecp.h>
#include <mbedtls/sha256.h>

#include <string.h>

#include "node_config.h"
#include "secrets.h"

/* ------------------------------------------------------------------ */
/* Identity                                                            */
/* ------------------------------------------------------------------ */

static const char *SERVICE_UUID = "48454d4e-594b-4c4b-8000-000000000001";
static const char *HELLO_UUID   = "48454d4e-594b-4c4b-8000-000000000002";
static const char *OFFER_UUID   = "48454d4e-594b-4c4b-8000-000000000003";

static const uint8_t PROTO_VERSION = 1;

static mbedtls_ecp_group g_group;
static mbedtls_mpi       g_priv;
static mbedtls_ecp_point g_pub;

static uint8_t  g_door_id[8];
static uint8_t  g_epoch[8];
static uint32_t g_counter;
static char     g_name[20];

static Preferences g_nvs;

static NimBLECharacteristic *g_offer_char = nullptr;

/* ------------------------------------------------------------------ */
/* Helpers                                                             */
/* ------------------------------------------------------------------ */

static int rng_cb(void *, unsigned char *buf, size_t len) {
    esp_fill_random(buf, len);
    return 0;
}

static void hex(const uint8_t *b, size_t n, char *out) {
    static const char *d = "0123456789abcdef";
    for (size_t i = 0; i < n; i++) {
        out[i * 2]     = d[b[i] >> 4];
        out[i * 2 + 1] = d[b[i] & 0x0F];
    }
    out[n * 2] = 0;
}

static bool parse_hex(const char *s, uint8_t *out, size_t n) {
    if (strlen(s) != n * 2) return false;
    for (size_t i = 0; i < n; i++) {
        auto nib = [](char c) -> int {
            if (c >= '0' && c <= '9') return c - '0';
            if (c >= 'a' && c <= 'f') return c - 'a' + 10;
            if (c >= 'A' && c <= 'F') return c - 'A' + 10;
            return -1;
        };
        int hi = nib(s[i * 2]), lo = nib(s[i * 2 + 1]);
        if (hi < 0 || lo < 0) return false;
        out[i] = (uint8_t)((hi << 4) | lo);
    }
    return true;
}

/* doc: door_id = SHA256("hemnyckel-door:" + lock_entity_id)[0..8] */
static void derive_door_id(void) {
    static const char prefix[] = "hemnyckel-door:";
    mbedtls_sha256_context ctx;
    mbedtls_sha256_init(&ctx);
    mbedtls_sha256_starts_ret(&ctx, 0);
    mbedtls_sha256_update_ret(&ctx, (const unsigned char *)prefix, sizeof(prefix) - 1);
    mbedtls_sha256_update_ret(&ctx, (const unsigned char *)HEMNYCKEL_LOCK_ENTITY,
                              strlen(HEMNYCKEL_LOCK_ENTITY));
    uint8_t digest[32];
    mbedtls_sha256_finish_ret(&ctx, digest);
    mbedtls_sha256_free(&ctx);
    memcpy(g_door_id, digest, sizeof(g_door_id));
}

/* ------------------------------------------------------------------ */
/* Key material                                                        */
/* ------------------------------------------------------------------ */

static bool load_key(void) {
    mbedtls_ecp_group_init(&g_group);
    mbedtls_mpi_init(&g_priv);
    mbedtls_ecp_point_init(&g_pub);

    if (mbedtls_ecp_group_load(&g_group, MBEDTLS_ECP_DP_SECP256R1) != 0) return false;

    g_nvs.begin("hk-node", false);
    size_t len = 32;
    uint8_t raw[32];
    if (g_nvs.getBytes("priv", raw, len) && len == 32) {
        mbedtls_mpi_read_binary(&g_priv, raw, 32);
    } else {
        if (mbedtls_ecp_gen_privkey(&g_group, &g_priv, rng_cb, nullptr) != 0) return false;
        uint8_t out[32];
        mbedtls_mpi_write_binary(&g_priv, out, 32);
        g_nvs.putBytes("priv", out, 32);
        Serial.println("[key] generated a new node key");
    }

    return mbedtls_ecp_mul(&g_group, &g_pub, &g_priv, &g_group.G, rng_cb, nullptr) == 0;
}

static bool load_state(void) {
    g_nvs.begin("hk-node", false);

    size_t n = 8;
    if (!(g_nvs.getBytes("epoch", g_epoch, n) && n == 8)) {
        esp_fill_random(g_epoch, sizeof(g_epoch));
        g_nvs.putBytes("epoch", g_epoch, sizeof(g_epoch));
    }

    // Written after every offer, so a clean reboot resumes at the last one.
    // The jump covers a board that was cut mid-offer or flashed with an older
    // firmware: without it a reboot re-offers counters the relay has already
    // seen, and every one of them is refused as a replay.
    g_counter = g_nvs.getUInt("counter", 0) + 16;
    g_nvs.putUInt("counter", g_counter);
    return true;
}

/* ------------------------------------------------------------------ */
/* Signing                                                            */
/* ------------------------------------------------------------------ */

static size_t der_int(uint8_t *out, const mbedtls_mpi *x) {
    size_t len = mbedtls_mpi_size(x);
    uint8_t tmp[33];
    mbedtls_mpi_write_binary(x, tmp, len);
    bool pad = (tmp[0] & 0x80) != 0;
    size_t n = 0;
    out[n++] = 0x02;
    out[n++] = (uint8_t)(len + (pad ? 1 : 0));
    if (pad) out[n++] = 0x00;
    memcpy(out + n, tmp, len);
    return n + len;
}

/* Sign the offer digest; returns DER length. */
static size_t sign_offer(const uint8_t *digest32, uint8_t *der, size_t der_max) {
    mbedtls_mpi r, s;
    mbedtls_mpi_init(&r);
    mbedtls_mpi_init(&s);

    if (mbedtls_ecdsa_sign(&g_group, &r, &s, &g_priv, digest32, 32, rng_cb, nullptr) != 0) {
        mbedtls_mpi_free(&r);
        mbedtls_mpi_free(&s);
        return 0;
    }

    uint8_t body[80];
    size_t bl = 0;
    bl += der_int(body + bl, &r);
    bl += der_int(body + bl, &s);

    if (bl + 2 > der_max) {
        mbedtls_mpi_free(&r);
        mbedtls_mpi_free(&s);
        return 0;
    }
    der[0] = 0x30;
    der[1] = (uint8_t)bl;
    memcpy(der + 2, body, bl);

    mbedtls_mpi_free(&r);
    mbedtls_mpi_free(&s);
    return bl + 2;
}

/* ------------------------------------------------------------------ */
/* Offer                                                              */
/* ------------------------------------------------------------------ */

static uint8_t g_presence = 0xFF;  /* PoC: no sensor fitted yet */

static void build_offer(const uint8_t *client_nonce, uint8_t *out, size_t *out_len) {
    g_counter++;
    // Persist before signing: a crash between here and the notification must not
    // let this counter be handed out twice.
    g_nvs.putUInt("counter", g_counter);

    uint8_t node_nonce[16];
    esp_fill_random(node_nonce, sizeof(node_nonce));

    /* digest input: "HKN1-offer" | door_id | counter | epoch | nonce | presence */
    uint8_t msg[64];
    size_t m = 0;
    memcpy(msg + m, "HKN1-offer", 10); m += 10;
    memcpy(msg + m, g_door_id, 8);     m += 8;
    uint32_t c = g_counter;
    msg[m++] = (uint8_t)(c & 0xFF);
    msg[m++] = (uint8_t)((c >> 8) & 0xFF);
    msg[m++] = (uint8_t)((c >> 16) & 0xFF);
    msg[m++] = (uint8_t)((c >> 24) & 0xFF);
    memcpy(msg + m, g_epoch, 8);       m += 8;
    memcpy(msg + m, node_nonce, 16);   m += 16;
    msg[m++] = g_presence;

    uint8_t digest[32];
    mbedtls_sha256(msg, m, digest, 0);

    uint8_t der[72];
    size_t der_len = sign_offer(digest, der, sizeof(der));
    if (der_len == 0) {
        *out_len = 0;
        return;
    }

    size_t n = 0;
    out[n++] = PROTO_VERSION;
    memcpy(out + n, g_door_id, 8);   n += 8;
    out[n++] = (uint8_t)(g_counter & 0xFF);
    out[n++] = (uint8_t)((g_counter >> 8) & 0xFF);
    out[n++] = (uint8_t)((g_counter >> 16) & 0xFF);
    out[n++] = (uint8_t)((g_counter >> 24) & 0xFF);
    memcpy(out + n, g_epoch, 8);     n += 8;
    memcpy(out + n, node_nonce, 16); n += 16;
    out[n++] = g_presence;
    uint32_t up = millis();
    out[n++] = (uint8_t)(up & 0xFF);
    out[n++] = (uint8_t)((up >> 8) & 0xFF);
    out[n++] = (uint8_t)((up >> 16) & 0xFF);
    out[n++] = (uint8_t)((up >> 24) & 0xFF);
    out[n++] = (uint8_t)der_len;
    memcpy(out + n, der, der_len);   n += der_len;

    *out_len = n;

    (void)client_nonce;  /* echoed only in the phone's payload, not here */
}

/* ------------------------------------------------------------------ */
/* Identity print                                                     */
/* ------------------------------------------------------------------ */

static void print_identity(void) {
    uint8_t raw[65];
    size_t raw_len = 0;
    if (mbedtls_ecp_point_write_binary(&g_group, &g_pub, MBEDTLS_ECP_PF_UNCOMPRESSED,
                                       &raw_len, raw, sizeof(raw)) != 0) {
        Serial.println("[key] could not export public key");
        return;
    }

    char pub[131], door[17], epoch[17];
    hex(raw, raw_len, pub);
    hex(g_door_id, sizeof(g_door_id), door);
    hex(g_epoch, sizeof(g_epoch), epoch);

    Serial.println();
    Serial.println("---- provision ----");
    Serial.printf("  name       %s\n", g_name);
    Serial.printf("  door_id    %s\n", door);
    Serial.printf("  epoch      %s\n", epoch);
    Serial.printf("  counter    %lu\n", (unsigned long)g_counter);
    Serial.printf("  pubkey     %s\n", pub);
    Serial.println("--------------------");
    Serial.println();
}

/* ------------------------------------------------------------------ */
/* Maintenance: BOOT held five seconds opens a WiFi window for OTA     */
/* ------------------------------------------------------------------ */

static const uint8_t kBootPin = 9;              // the only button on the board
static const uint32_t kMaintenanceHold = 5000;  // how long it must be held
static const uint32_t kMaintenanceWindow = 10UL * 60UL * 1000UL;

static bool g_maintenance = false;

static void start_maintenance(void) {
    if (g_maintenance) return;
    g_maintenance = true;

    Serial.println("[ota] BOOT held - WiFi and OTA for ten minutes");
    // The radio is shared: stop advertising so the transfer is not fighting a
    // scanner, and so no phone can try to unlock mid-update.
    NimBLEDevice::getAdvertising()->stop();

    if (strlen(HEMNYCKEL_WIFI_SSID) == 0) {
        Serial.println("[ota] no credentials in secrets.h - staying a BLE node");
        g_maintenance = false;
        NimBLEDevice::getAdvertising()->start();
        return;
    }

    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);
    WiFi.begin(HEMNYCKEL_WIFI_SSID, HEMNYCKEL_WIFI_PASS);
    uint32_t start = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - start < 20000) delay(200);
    if (WiFi.status() != WL_CONNECTED) {
        Serial.println("[ota] could not join the network - back to BLE");
        g_maintenance = false;
        NimBLEDevice::getAdvertising()->start();
        return;
    }

    Serial.printf("[ota] %s at %s\n", g_name, WiFi.localIP().toString().c_str());
    MDNS.begin(g_name);
    ArduinoOTA.setHostname(g_name);
    if (strlen(HEMNYCKEL_OTA_PASSWORD) > 0) {
        ArduinoOTA.setPassword(HEMNYCKEL_OTA_PASSWORD);
    }
    ArduinoOTA.begin();

    uint32_t until = millis() + kMaintenanceWindow;
    while (millis() < until) {
        ArduinoOTA.handle();
        delay(10);
    }
    Serial.println("[ota] closing the window");
    ESP.restart();
}

/* ------------------------------------------------------------------ */
/* BLE                                                                */
/* ------------------------------------------------------------------ */

class ServerCallbacks : public NimBLEServerCallbacks {
    void onConnect(NimBLEServer *, ble_gap_conn_desc *) override {
        Serial.println("[ble] connected");
    }

    void onDisconnect(NimBLEServer *) override {
        Serial.println("[ble] disconnected, advertising again");
        NimBLEDevice::startAdvertising();
    }
};

class HelloCallbacks : public NimBLECharacteristicCallbacks {
    void onWrite(NimBLECharacteristic *c, ble_gap_conn_desc *) override {
        std::string v = c->getValue();
        const uint8_t *p = (const uint8_t *)v.data();
        size_t len = v.length();

        if (len < 2 || p[0] != PROTO_VERSION) {
            Serial.println("[hello] bad frame");
            return;
        }
        uint8_t idlen = p[1];
        if (len < 2u + idlen + 16u) {
            Serial.println("[hello] short frame");
            return;
        }

        char device_id[34];
        size_t copy = idlen < 32 ? idlen : 32;
        memcpy(device_id, p + 2, copy);
        device_id[copy] = 0;

        const uint8_t *client_nonce = p + 2 + idlen;

        uint8_t offer[128];
        size_t offer_len = 0;
        build_offer(client_nonce, offer, &offer_len);
        if (offer_len == 0) {
            Serial.println("[offer] signing failed");
            return;
        }

        g_offer_char->setValue(offer, offer_len);
        g_offer_char->notify();

        char nhex[33];
        hex(client_nonce, 16, nhex);
        Serial.printf("[offer] device=%s counter=%lu client_nonce=%s siglen=%u\n",
                      device_id, (unsigned long)g_counter, nhex,
                      (unsigned)(offer_len - 43));
    }
};

/* ------------------------------------------------------------------ */
/* Setup                                                              */
/* ------------------------------------------------------------------ */

void setup() {
    Serial.begin(115200);
    pinMode(kBootPin, INPUT_PULLUP);
    delay(400);

    Serial.println();
    Serial.printf("Hemnyckel door node %s\n", HEMNYCKEL_VERSION);

    if (!load_key()) {
        Serial.println("[key] FATAL: could not load or generate key");
    }
    load_state();
    derive_door_id();

    char id4[5];
    char door[17];
    hex(g_door_id, sizeof(g_door_id), door);
    memcpy(id4, door, 4);
    id4[4] = 0;
    snprintf(g_name, sizeof(g_name), "HK-%s", id4);

    NimBLEDevice::init(g_name);
    NimBLEDevice::setMTU(247);

    NimBLEServer *server = NimBLEDevice::createServer();
    server->setCallbacks(new ServerCallbacks());

    NimBLEService *svc = server->createService(SERVICE_UUID);

    NimBLECharacteristic *hello =
        svc->createCharacteristic(HELLO_UUID, NIMBLE_PROPERTY::WRITE);
    hello->setCallbacks(new HelloCallbacks());

    g_offer_char = svc->createCharacteristic(OFFER_UUID, NIMBLE_PROPERTY::NOTIFY);

    svc->start();

    NimBLEAdvertising *adv = NimBLEDevice::getAdvertising();
    adv->addServiceUUID(SERVICE_UUID);
    adv->setScanResponse(true);
    adv->setMinPreferred(0x06);
    // 100–200 ms, not 20–40: a phone that has to average a few readings needs
    // them within a fraction of a second, and nobody needs a node that shouts
    // fifty times a second at its own door.
    adv->setMinInterval(160);
    adv->setMaxInterval(320);
    adv->start();

    print_identity();
    Serial.printf("[ble] advertising as %s\n", g_name);
}

void loop() {
    // BOOT is GPIO9; held five seconds while the node is running (not at reset,
    // which would be the ROM's download mode) it opens a maintenance window.
    static bool down = false;
    static uint32_t since = 0;
    bool pressed = digitalRead(kBootPin) == LOW;
    if (pressed && !down) {
        down = true;
        since = millis();
    } else if (!pressed) {
        down = false;
    } else if (!g_maintenance && millis() - since > kMaintenanceHold) {
        start_maintenance();
    }

    if (Serial.available()) {
        int c = Serial.read();
        if (c == 'i' || c == 'I') print_identity();
        if (c == 'p' || c == 'P') {
            Serial.printf("[presence] %s\n",
                          g_presence == 0xFF ? "unknown" : (g_presence ? "yes" : "no"));
        }
    }
    delay(20);
}
