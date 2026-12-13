// Read the Player's literal package/version fields without an on-device SDK.
// Limited to ordinary single-disk APKs with stored or deflated binary XML.
// Follows the AXML layout used by remote_flutter/lib/util/apk_manifest.dart.
#ifndef LMW_APK_MANIFEST_H
#define LMW_APK_MANIFEST_H
#include <zlib.h>

#define LMW_XML_LIMIT (1024u * 1024u)
typedef struct { uint32_t code; char name[128]; } lmw_apk_version;

static uint16_t apk_u16(const unsigned char *p) {
    return p[0] | ((uint16_t)p[1] << 8);
}
static uint32_t apk_u32(const unsigned char *p) {
    return apk_u16(p) | ((uint32_t)apk_u16(p + 2) << 16);
}

// Only short ASCII keys, package names and release versions are needed.
static int apk_string(const unsigned char *pool, uint32_t index, char *out, size_t cap) {
    uint32_t size = apk_u32(pool + 4), count = apk_u32(pool + 8);
    uint32_t header = apk_u16(pool + 2), start = apk_u32(pool + 20);
    if (index >= count || start > size || start < header || count > (start - header) / 4) return 0;
    uint32_t pos = apk_u32(pool + header + index * 4);
    if (pos >= size - start || size - start - pos < 2) return 0;
    const unsigned char *p = pool + start + pos;
    int utf8 = (apk_u32(pool + 16) & 0x100) != 0;
    size_t len = utf8 ? p[1] : apk_u16(p), width = utf8 ? 1 : 2;
    if (!len || len >= cap || (utf8 && p[0] != len) ||
        2 + (len + 1) * width > size - start - pos) return 0;
    p += 2;
    for (size_t i = 0; i <= len; ++i, p += width) {
        unsigned c = utf8 ? *p : apk_u16(p);
        if (i == len ? c != 0 : (c < 33 || c > 126)) return 0;
        out[i] = (char)c;
    }
    return 1;
}

static int apk_parse_xml(const unsigned char *xml, size_t length, lmw_apk_version *version) {
    if (length < 8 || apk_u16(xml) != 3 || apk_u16(xml+2) != 8 || apk_u32(xml+4) != length) return 0;
    const unsigned char *pool = NULL;
    for (size_t pos = 8; pos + 8 <= length;) {
        const unsigned char *chunk = xml + pos;
        size_t header = apk_u16(chunk+2), size = apk_u32(chunk+4);
        if (header < 8 || size < header || size > length - pos) return 0;
        pos += size;
        if (apk_u16(chunk) == 1) {
            if (pool || header < 28) return 0;
            pool = chunk;
        }
        if (apk_u16(chunk) != 0x102) continue;
        char key[128], pkg[128];
        if (!pool || header != 16 || size < 36 ||
            !apk_string(pool, apk_u32(chunk+20), key, sizeof(key)) || strcmp(key, "manifest")) return 0;
        size_t offset = 16 + apk_u16(chunk+24), stride = apk_u16(chunk+26), count = apk_u16(chunk+28);
        if (stride < 20 || offset < 36 || offset > size || count > (size - offset) / stride) return 0;
        int found_pkg = 0;
        for (size_t i = 0; i < count; i++) {
            const unsigned char *attr = chunk + offset + i * stride;
            if (!apk_string(pool, apk_u32(attr+4), key, sizeof(key)) || apk_u16(attr+12) != 8) return 0;
            uint32_t value = apk_u32(attr+16);
            if (!strcmp(key, "package")) {
                if (found_pkg || attr[15] != 3 || !apk_string(pool, value, pkg, sizeof(pkg)) || strcmp(pkg, LMW_PKG)) return 0;
                found_pkg = 1;
            } else if (!strcmp(key, "versionCode")) {
                if (version->code || (attr[15] != 16 && attr[15] != 17) || !value || value > INT32_MAX) return 0;
                version->code = value;
            } else if (!strcmp(key, "versionName")) {
                if (version->name[0] || attr[15] != 3 || !apk_string(pool, value, version->name, sizeof(version->name))) return 0;
            }
        }
        return found_pkg && version->code && version->name[0];
    }
    return 0;
}

static int apk_extract_xml(FILE *file, const unsigned char *entry, long directory, lmw_apk_version *version) {
    unsigned char local[30], name[sizeof("AndroidManifest.xml")-1];
    uint32_t compressed = apk_u32(entry+20), size = apk_u32(entry+24), pos = apk_u32(entry+42);
    unsigned method = apk_u16(entry+10);
    if (!compressed || !size || compressed > LMW_XML_LIMIT || size > LMW_XML_LIMIT ||
        (method != 0 && method != 8) || (apk_u16(entry+8) & 1) || pos >= (uint32_t)directory ||
        fseek(file, pos, SEEK_SET) || fread(local, 1, sizeof(local), file) != sizeof(local) ||
        apk_u32(local) != 0x04034b50 || apk_u16(local+8) != method || apk_u16(local+26) != sizeof(name) ||
        fread(name, 1, sizeof(name), file) != sizeof(name) || memcmp(name, "AndroidManifest.xml", sizeof(name)) ||
        fseek(file, apk_u16(local+28), SEEK_CUR)) return 0;
    long data = ftell(file);
    if (data < 0 || data > directory || compressed > (uint32_t)(directory-data)) return 0;
    unsigned char *input = malloc(compressed), *xml = malloc(size);
    int ok = 0;
    if (!xml || !input || fread(input, 1, compressed, file) != compressed) goto done;
    if (method == 0) {
        if (compressed != size) goto done;
        memcpy(xml, input, size);
    } else {
        z_stream z = {0};
        z.next_in = input; z.avail_in = compressed;
        z.next_out = xml; z.avail_out = size;
        if (inflateInit2(&z, -MAX_WBITS) != Z_OK) goto done;
        int rc = inflate(&z, Z_FINISH);
        inflateEnd(&z);
        if (rc != Z_STREAM_END || z.total_in != compressed || z.total_out != size) goto done;
    }
    ok = crc32(0, xml, size) == apk_u32(entry+16) && apk_parse_xml(xml, size, version);
done:
    free(input); free(xml);
    return ok;
}

static int lmw_apk_manifest_version(const char *path, lmw_apk_version *version) {
    int fd = open(path, O_RDONLY | O_NOFOLLOW);
    if (fd < 0) return 0;
    struct stat st;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_size < 22 || st.st_size > INT32_MAX) {
        close(fd); return 0;
    }
    FILE *file = fdopen(fd, "rb");
    if (!file) { close(fd); return 0; }
    // Android release APKs have a ZIP32 central directory and no ZIP comment.
    unsigned char end[22], entry[46], manifest[46];
    int found = 0, ok = 0;
    if (fseek(file, -22, SEEK_END) || fread(end, 1, sizeof(end), file) != sizeof(end) ||
        apk_u32(end) != 0x06054b50 || apk_u32(end+4) || apk_u16(end+20) ||
        apk_u16(end+8) != apk_u16(end+10)) goto done;
    uint32_t directory = apk_u32(end+16), limit = (uint32_t)st.st_size - 22;
    if (directory >= limit || apk_u32(end+12) != limit - directory || fseek(file, directory, SEEK_SET)) goto done;
    for (unsigned i = 0; i < apk_u16(end+10); i++) {
        if (fread(entry, 1, sizeof(entry), file) != sizeof(entry) || apk_u32(entry) != 0x02014b50) goto done;
        unsigned skip = apk_u16(entry+30) + apk_u16(entry+32);
        unsigned char name[sizeof("AndroidManifest.xml")-1];
        if (apk_u16(entry+28) == sizeof(name)) {
            if (fread(name, 1, sizeof(name), file) != sizeof(name)) goto done;
            if (!memcmp(name, "AndroidManifest.xml", sizeof(name))) {
                if (found) goto done;
                memcpy(manifest, entry, sizeof(entry)); found = 1;
            }
        } else skip += apk_u16(entry+28);
        if (fseek(file, skip, SEEK_CUR)) goto done;
    }
    memset(version, 0, sizeof(*version));
    ok = found && ftell(file) == (long)limit && apk_extract_xml(file, manifest, directory, version);
done:
    fclose(file);
    return ok;
}
#endif
