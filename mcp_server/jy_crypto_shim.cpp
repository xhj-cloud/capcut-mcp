// 剪映 Pro 草稿加解密 shim
//
// dlopen 剪映 app 自带的 libvideoeditor.dylib，调用其导出的
// lvve::EncryptUtils::encrypt / decrypt（AES-GCM，密钥内嵌在 app 中，
// 无需也不应该自行实现密钥）。
//
// 用法:
//   jy_crypto_shim <encrypt|decrypt> <in_file> <out_file>
// 环境变量:
//   JY_DYLIB  指定 libvideoeditor.dylib 路径（缺省: /Applications 下搜 VideoFusion*）
// 退出码: 0 成功; 1 失败(错误在 stderr); 2 用法错误
//
// ABI 说明 (Itanium, arm64): 返回 std::string 的函数把隐藏出参放 x0，
// 成员函数 this 在 x1。EncryptUtils 各函数不读 this，可传 NULL。
// 实测 (app 10.8.0): 明文 >= 50 字节往返一致; < 50 字节解密端抛异常
// （真实草稿 JSON 均为数百字节以上，不受影响）。

#include <dlfcn.h>
#include <glob.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <fstream>
#include <sstream>
#include <string>

typedef void (*enable_t)(void*, bool);
typedef std::string (*enc_t)(void*, const std::string&);
typedef std::string (*dec_t)(void*, const std::string&, const std::string&, bool&);

static const char* SYM_ENABLE =
    "_ZN4lvve12EncryptUtils6enableEb";
static const char* SYM_ENCRYPT =
    "_ZN4lvve12EncryptUtils7encryptERKNSt3__112basic_stringIcNS1_11char_traitsIcEENS1_9allocatorIcEEEE";
static const char* SYM_DECRYPT =
    "_ZN4lvve12EncryptUtils7decryptERKNSt3__112basic_stringIcNS1_11char_traitsIcEENS1_9allocatorIcEEEES9_Rb";

static int read_file(const char* path, std::string& out) {
    std::ifstream f(path, std::ios::binary);
    if (!f) return -1;
    std::stringstream ss;
    ss << f.rdbuf();
    out = ss.str();
    return 0;
}

int main(int argc, char** argv) {
    if (argc != 4) {
        fprintf(stderr, "usage: jy_crypto_shim <encrypt|decrypt> <in> <out>\n");
        return 2;
    }
    const std::string mode = argv[1];

    // 定位 dylib
    std::string libpath;
    const char* env = getenv("JY_DYLIB");
    if (env && *env) {
        libpath = env;
    } else {
        glob_t g;
        if (glob("/Applications/*[Vv]ideoFusion*.app/Contents/Frameworks/"
                 "libvideoeditor.dylib", 0, nullptr, &g) == 0 &&
            g.gl_pathc > 0) {
            libpath = g.gl_pathv[0];
        }
        globfree(&g);
    }
    if (libpath.empty()) {
        fprintf(stderr, "未找到 libvideoeditor.dylib（可用 JY_DYLIB 指定）\n");
        return 1;
    }
    void* h = dlopen(libpath.c_str(), RTLD_NOW | RTLD_LOCAL);
    if (!h) {
        fprintf(stderr, "dlopen 失败: %s\n", dlerror());
        return 1;
    }
    auto enable = (enable_t)dlsym(h, SYM_ENABLE);
    auto enc = (enc_t)dlsym(h, SYM_ENCRYPT);
    auto dec = (dec_t)dlsym(h, SYM_DECRYPT);
    if (!enable || !enc || !dec) {
        fprintf(stderr, "EncryptUtils 符号缺失（app 版本不兼容?）\n");
        return 1;
    }

    std::string in;
    if (read_file(argv[2], in) != 0) {
        fprintf(stderr, "读不到 %s\n", argv[2]);
        return 1;
    }
    while (!in.empty() &&
           (in.back() == '\n' || in.back() == '\r' ||
            in.back() == ' ' || in.back() == '\t'))
        in.pop_back();

    std::string out;
    try {
        if (mode == "encrypt") {
            enable(nullptr, true);
            if (in.size() < 50)
                fprintf(stderr, "警告: 明文 <50 字节，未验证兼容\n");
            out = enc(nullptr, in);
            if (out.empty()) {
                fprintf(stderr, "加密失败: 输出为空\n");
                return 1;
            }
        } else if (mode == "decrypt") {
            bool ok = false;
            out = dec(nullptr, in, std::string("{}"), ok);
            if (!ok || out.empty()) {
                fprintf(stderr, "解密失败 (ok=%d len=%zu)\n", ok, out.size());
                return 1;
            }
        } else {
            fprintf(stderr, "未知模式: %s\n", mode.c_str());
            return 2;
        }
    } catch (const std::exception& e) {
        fprintf(stderr, "解密/加密异常: %s\n", e.what());
        return 1;
    }

    std::ofstream o(argv[3], std::ios::binary);
    if (!o) {
        fprintf(stderr, "写不了 %s\n", argv[3]);
        return 1;
    }
    o << out;
    return 0;
}
