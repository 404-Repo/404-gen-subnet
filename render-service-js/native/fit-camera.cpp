// Fit the reference camera from the final scene's triangle positions and colors.
// stdin: 96x96 RGB, then the renderer's little-endian, packed mesh stream.
// stdout: camera angles in degrees and distance in scene units.
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <random>
#include <stdexcept>
#include <unordered_map>
#include <utility>
#include <vector>

namespace {
using std::array;
using std::vector;
using Byte = std::uint8_t;
using Index = std::uint32_t;

void require(bool valid) {
    if (!valid) throw std::runtime_error("Invalid camera fitting input");
}

float square(float x) { return x * x; }

struct Vec {
    float x, y, z;
    Vec operator+(Vec v) const { return {x + v.x, y + v.y, z + v.z}; }
    Vec operator-(Vec v) const { return {x - v.x, y - v.y, z - v.z}; }
    Vec operator*(float s) const { return {x * s, y * s, z * s}; }
    Vec mul(Vec v) const { return {x * v.x, y * v.y, z * v.z}; }
    float dot(Vec v) const { return x * v.x + y * v.y + z * v.z; }
    float length() const { return std::sqrt(dot(*this)); }
    // A validated unit-cube scene fits inside this sphere, nearer than any fitted camera.
    bool projectable() const { return dot(*this) <= 1.f; }
    Vec cross(Vec v) const { return {y * v.z - z * v.y, z * v.x - x * v.z, x * v.y - y * v.x}; }
    Vec gamma() const {
        return {std::sqrt(std::max(0.f, x)), std::sqrt(std::max(0.f, y)), std::sqrt(std::max(0.f, z))};
    }
};

Vec gray(float value) { return {value, value, value}; }

// Read the validator's fixed-width records. Check counts before allocating or indexing.
struct Reader {
    size_t remaining = 100'000'000;

    template<class T>
    vector<T> read(size_t count) {
        require(count <= remaining / sizeof(T));
        remaining -= count * sizeof(T);
        vector<T> records(count);
        if (count) require(std::fread(records.data(), sizeof(T), count, stdin) == count);
        return records;
    }
};

struct Vertex {
    Vec position;
    float u, v;
};
struct Attributes {
    Byte normal[4], color[4];
};
struct Instance {
    float matrix[16];
    Vec color;

    Vec apply(Vec p) const {
        const float* m = matrix;
        Vec x{m[0], m[1], m[2]}, y{m[4], m[5], m[6]}, z{m[8], m[9], m[10]}, offset{m[12], m[13], m[14]};
        return x * p.x + y * p.y + z * p.z + offset;
    }
};
struct Group { Index first, end, material; };
struct Material {
    Vec color, emissive;
    float alphaMap, opaque, opacity, transmission, vertexColors, texture, side, alphaTest;

    float surfaceOpacity() const { return opaque ? 1.f : opacity; }
    // Three.js applies the cutout before forcing opaque fragments to full opacity.
    bool covers(float alpha) const { return alpha >= alphaTest && (opaque || alpha > 0); }
};
static_assert(sizeof(Vertex) == 20 && sizeof(Attributes) == 8 && sizeof(Instance) == 76);
static_assert(sizeof(Group) == 12 && sizeof(Material) == 56);

struct Texture {
    Index width, height, channels, flip, clampS, clampT, srgb;
    array<float, 9> matrix;
    vector<Byte> pixels;

    const Byte* texel(float u, float v) const {
        // A flat axis can yield an undefined UV. Use the missing-coordinate
        // default before the transform so 0 * NaN cannot erase the other axis.
        auto coordinate = [](float x) { return std::isfinite(x) ? x : 0.f; };
        u = coordinate(u);
        v = coordinate(v);
        float s = coordinate(matrix[0] * u + matrix[3] * v + matrix[6]);
        float t = coordinate(matrix[1] * u + matrix[4] * v + matrix[7]);
        s = clampS ? std::clamp(s, 0.f, 1.f) : s - std::floor(s);
        t = clampT ? std::clamp(t, 0.f, 1.f) : t - std::floor(t);
        if (flip) t = 1 - t;
        Index row = std::min(height - 1, Index(height * t));
        Index col = std::min(width - 1, Index(width * s));
        return pixels.data() + (row * width + col) * channels;
    }

    Vec lookup(float u, float v, float& alpha) const {
        const Byte* p = texel(u, v);
        if (channels == 4) alpha *= p[3] / 255.f;
        Vec color = channels == 1 ? gray(p[0] / 255.f)
            : Vec{float(p[0]), float(p[1]), channels > 2 ? float(p[2]) : 0.f} * (1.f / 255);
        return srgb ? color.mul(color) : color;
    }

    float green(float u, float v) const {
        float value = channels > 1 ? texel(u, v)[1] / 255.f : 0.f;
        return srgb ? square(value) : value;
    }
};

struct Mesh {
    vector<Vertex> vertices;
    vector<Attributes> attributes;
    vector<Index> indices;
    vector<Instance> instances;
    vector<Group> groups;
};

struct Scene {
    vector<Mesh> meshes;
    vector<Material> materials;
    vector<Texture> textures;
};

Scene readScene(Reader& reader) {
    Scene scene;
    const auto header = reader.read<Index>(5);
    require(header[0] == 131305 && header[1] <= 200);
    scene.materials = reader.read<Material>(header[2]);
    for (const auto& m : scene.materials) {
        for (float id : {m.texture, m.alphaMap}) {
            require(id == -1 || (id >= 0 && id < header[3] && id == std::floor(id)));
        }
        require(std::isfinite(m.opacity));
    }

    size_t textureBytes = 4 * 1024 * 1024;
    for (Index i = 0; i < header[3]; ++i) {
        const auto d = reader.read<Index>(7);
        require(d[0] && d[1] && d[2] >= 1 && d[2] <= 4);
        require(d[0] <= textureBytes / d[1] / d[2]);
        size_t bytes = d[0] * d[1] * d[2];
        textureBytes -= bytes;
        scene.textures.push_back({d[0], d[1], d[2], d[3], d[4], d[5], d[6],
                                  reader.read<array<float, 9>>(1).front(), reader.read<Byte>(bytes)});
    }
    size_t vertices = 0, instances = 0;
    for (Index i = 0; i < header[1]; ++i) {
        const auto d = reader.read<Index>(4);
        vertices += d[0];
        instances += d[2];
        // Non-instanced meshes also carry one world transform.
        require(vertices <= 250'000 && instances <= 50'000 + header[1]);
        Mesh mesh{reader.read<Vertex>(d[0]), reader.read<Attributes>(d[0]), reader.read<Index>(d[1]),
                  reader.read<Instance>(d[2]), reader.read<Group>(d[3])};
        for (const Group& group : mesh.groups) {
            require(group.first <= group.end && group.end <= (d[1] ? d[1] : d[0]));
            require(group.material < scene.materials.size());
            if (!mesh.indices.empty()) {
                for (Index j = group.first; j < group.end; ++j) require(mesh.indices[j] < d[0]);
            }
        }
        scene.meshes.push_back(std::move(mesh));
    }
    require(std::fgetc(stdin) == EOF && !std::ferror(stdin));
    return scene;
}

struct Corner {
    Vec position, color;
    float u, v, alpha;
};

using Coverage = std::unordered_map<const Group*, bool>;

template<class Visit>
void triangles(const Scene& scene, const Coverage& coverage, Visit visit) {
    vector<Corner> corners;
    for (const Mesh& mesh : scene.meshes) {
        corners.resize(mesh.vertices.size());
        for (const Instance& instance : mesh.instances) {
            for (size_t i = 0; i < corners.size(); ++i) {
                const Vertex& v = mesh.vertices[i];
                const Byte* c = mesh.attributes[i].color;
                Vec rgb{square(c[0] / 255.f), square(c[1] / 255.f), square(c[2] / 255.f)};
                Vec p = instance.apply(v.position);
                corners[i] = {p, rgb, v.u, v.v, c[3] / 255.f};
            }
            auto at = [&](Index i) { return mesh.indices.empty() ? i : mesh.indices[i]; };
            for (const Group& g : mesh.groups) {
                Material m = scene.materials[g.material];
                if (m.surfaceOpacity() < .045f) continue;
                auto found = coverage.find(&g);
                if (found != coverage.end() && !found->second) continue;
                m.color = m.color.mul(instance.color);
                for (Index i = g.first; i + 2 < g.end; i += 3) {
                    Index a = at(i), b = at(i + 1), c = at(i + 2);
                    if (a == b || b == c || c == a) continue;
                    visit(corners[a], corners[b], corners[c], m, g);
                }
            }
        }
    }
}

struct Sample { Vec position, color; };

vector<Sample> sampleSurface(const Scene& scene, const Coverage& previous = {}) {
    // Two passes keep memory proportional to the source mesh, even with many
    // instances. Sort probes by area for a single traversal, then restore RNG
    // order so the coarse and fine passes use the same prefixes as the benchmark.
    auto weight = [](const Corner& a, const Corner& b, const Corner& c, const Material& m) {
        // Exclude fully discarded faces before they take probes from the visible surface.
        float maxAlpha = m.opacity;
        if (m.vertexColors) maxAlpha *= std::max({a.alpha, b.alpha, c.alpha});
        if (!m.covers(maxAlpha)) return 0.f;
        float area = (b.position - a.position).cross(c.position - a.position).length();
        return std::min(.02f, area) * std::min(1.f, m.surfaceOpacity() * 2);
    };
    double total = 0;
    triangles(scene, previous, [&](auto& a, auto& b, auto& c, auto& m, auto&) { total += weight(a, b, c, m); });
    if (total == 0) return {};  // For points or lines only, the camera prior determines the pose.

    constexpr size_t count = 7400;
    struct Probe { double area; float i, j; size_t index; };
    std::mt19937 generator(15000);
    std::uniform_real_distribution<float> uniform(0, 1);
    vector<Probe> probes;
    probes.reserve(count);
    for (size_t n = 0; n < count; ++n) {
        double area = uniform(generator) * total;
        float i = uniform(generator), j = uniform(generator);
        if (i + j > 1) { i = 1 - i; j = 1 - j; }
        probes.push_back({area, i, j, n});
    }
    std::sort(probes.begin(), probes.end(), [](const Probe& p, const Probe& q) { return p.area < q.area; });

    vector<Sample> samples(count);
    array<bool, count> visible{};
    double area = 0;
    auto probe = probes.begin();
    Coverage coverage;
    triangles(scene, previous, [&](const Corner& a, const Corner& b, const Corner& c, const Material& m, const Group& g) {
        area += weight(a, b, c, m);
        while (probe != probes.end() && probe->area <= area) {
            float i = probe->i, j = probe->j, k = 1 - i - j;
            size_t index = probe++->index;
            Vec position = a.position * i + b.position * j + c.position * k;
            Vec base = m.color;
            float alpha = m.opacity;
            if (m.vertexColors) {
                base = base.mul(a.color * i + b.color * j + c.color * k);
                // Preserve constant alpha exactly at the cutout threshold.
                alpha *= c.alpha + (a.alpha - c.alpha) * i + (b.alpha - c.alpha) * j;
            }
            if ((m.texture >= 0 || m.alphaMap >= 0) && position.projectable()) {
                float u = a.u * i + b.u * j + c.u * k, v = a.v * i + b.v * j + c.v * k;
                if (m.texture >= 0) base = base.mul(scene.textures[Index(m.texture)].lookup(u, v, alpha));
                if (m.alphaMap >= 0) alpha *= scene.textures[Index(m.alphaMap)].green(u, v);
            }
            bool covered = m.covers(alpha);
            if (previous.empty()) coverage[&g] |= covered;
            if (!covered) continue;
            alpha = (m.opaque ? 1.f : alpha) * (1 - .74f * m.transmission);
            Vec color = (base * .8f + m.emissive * .75f).gamma();
            samples[index] = {position, color * alpha + gray(.91f * (1 - alpha))};
            visible[index] = true;
        }
    });
    require(probe == probes.end());
    // A group can use just the transparent part of a texture. Redistribute its
    // probes once, with the same seed, if none of its samples survived.
    for (const auto& entry : coverage) {
        if (!entry.second) return sampleSurface(scene, coverage);
    }
    size_t used = 0;
    for (size_t n = 0; n < count; ++n) {
        if (visible[n]) samples[used++] = samples[n];
    }
    samples.resize(used);
    return samples;
}

constexpr int side = 36;
constexpr int cells = side * side;
constexpr float radians = 3.14159265359f / 180;
struct TargetPixel { Vec color; float foreground; };
using Target = array<TargetPixel, cells>;

struct Bounds {
    float x0 = 9, y0 = 9, x1 = -9, y1 = -9;
    void add(float x, float y) {
        x0 = std::min(x0, x); y0 = std::min(y0, y);
        x1 = std::max(x1, x); y1 = std::max(y1, y);
    }
    float centerX() const { return (x0 + x1) * .5f; }
    float centerY() const { return (y0 + y1) * .5f; }
    float width() const { return std::max(x1 - x0, y1 - y0); }
};

Target readReference(Reader& reader) {
    auto rgb = reader.read<Byte>(96 * 96 * 3);
    auto color = [&](int i) {
        return Vec{float(rgb[3 * i]), float(rgb[3 * i + 1]), float(rgb[3 * i + 2])} * (1.f / 255);
    };
    // Estimate a background per scanline from the three outer columns on each side.
    array<float, 96 * 96> mask;
    Bounds box{100, 100, -9, -9};
    for (int y = 0; y < 96; ++y) {
        Vec bg{};
        for (int x = 0; x < 3; ++x) bg = bg + (color(y * 96 + x) + color(y * 96 + 95 - x)) * (1.f / 6);
        for (int x = 0; x < 96; ++x) {
            Vec d = color(y * 96 + x) - bg;
            float delta = d.length() + .8f * (std::max({d.x, d.y, d.z}) - std::min({d.x, d.y, d.z}));
            mask[y * 96 + x] = std::clamp((delta - .11f) * 6, 0.f, 1.f);
            if (delta > .325f && x > 0 && x < 95 && y > 0 && y < 95) box.add(x, y);
        }
    }
    if (box.width() < 30) box = {4, 4, 91, 91};

    Target target{};
    for (int y = 0; y < side; ++y) {
        for (int x = 0; x < side; ++x) {
            auto& pixel = target[y * side + x];
            for (int j = 0; j < 3; ++j) {
                for (int i = 0; i < 3; ++i) {
                    int u = std::round(box.centerX() + (x + (i + .5f) / 3 - side * .5f) * (box.width() + 1) / (side - 3));
                    int v = std::round(box.centerY() + (y + (j + .5f) / 3 - side * .5f) * (box.width() + 1) / (side - 3));
                    if (u < 0 || u >= 96 || v < 0 || v >= 96) continue;
                    int t = v * 96 + u;
                    pixel.color = pixel.color + color(t) * mask[t];
                    pixel.foreground += mask[t];
                }
            }
            if (pixel.foreground > .001f) pixel.color = pixel.color * (1 / pixel.foreground);
            pixel.foreground /= 9;
        }
    }
    return target;
}

struct Basis { Vec x, y, z; };
struct Camera {
    float az, el, roll, distance;
    Basis axes() const {
        float a = az * radians, e = el * radians, r = roll * radians;
        Vec z{std::sin(a) * std::cos(e), std::sin(e), std::cos(a) * std::cos(e)};
        Vec x{std::cos(a), 0, -std::sin(a)}, y = z.cross(x);
        return {x * std::cos(r) + y * std::sin(r), y * std::cos(r) - x * std::sin(r), z};
    }
};
struct Score {
    float error;
    Camera camera;
    bool operator<(const Score& other) const { return error < other.error; }
};

Score evaluate(const Target& target, const vector<Sample>& samples, Camera cam, size_t limit = 7250) {
    const Basis basis = cam.axes();
    size_t count = std::min(samples.size(), limit);
    Bounds box;
    array<Vec, 7250> projected;
    for (size_t i = 0; i < count; ++i) {
        Vec p = samples[i].position;
        // A degenerate face may contain NaNs even after bounding-box validation.
        // Keep its slot in the sample sequence but never project it into the depth map.
        if (!p.projectable()) {
            projected[i] = {0, 0, -10};
            continue;
        }
        float z = basis.z.dot(p);
        float scale = cam.distance / (cam.distance - z);
        projected[i] = {basis.x.dot(p) * scale, basis.y.dot(p) * -scale, z};
        box.add(projected[i].x, projected[i].y);
    }

    float scale = (side - 3) / std::max(.001f, box.width());
    float ox = side * .5f - scale * box.centerX(), oy = side * .5f - scale * box.centerY();
    array<float, cells> depth;
    depth.fill(-10.f);
    array<Vec, cells> rgb;
    for (size_t i = 0; i < count; ++i) {
        Vec p = projected[i];
        int j = int(p.y * scale + oy) * side + int(p.x * scale + ox);
        if (j >= 0 && j < cells && p.z > depth[j]) {
            depth[j] = p.z;
            rgb[j] = samples[i].color;
        }
    }

    // Score silhouette occupancy and foreground color, with a soft camera prior.
    float error = 0;
    for (int y = 1; y < side - 1; ++y) {
        for (int x = 1; x < side - 1; ++x) {
            int i = y * side + x;
            int adjacent = (depth[i - 1] > -9) + (depth[i + 1] > -9) + (depth[i - side] > -9) + (depth[i + side] > -9);
            float weight = depth[i] > -9 ? .8f + adjacent * .05f : adjacent * .13f;
            const auto& pixel = target[i];
            error += square(weight - pixel.foreground);
            if (depth[i] > -9 && pixel.foreground > .05f) {
                Vec d = rgb[i] - pixel.color;
                Vec h = d - gray((d.x + d.y + d.z) * .33333f);
                error += pixel.foreground * std::min(.83f, .55f * d.dot(d) + 1.2f * h.dot(h));
            }
        }
    }
    float prior = 50.f * (1 - std::cos(cam.az * radians)) + 67.f * (1 - std::cos(cam.roll * radians))
                + 85.f * square(std::sin(cam.el * radians) - .245f) + 6.f * square((cam.distance - 4.5f) / .9f) * .12f;
    return {error + prior, cam};
}

Camera fit(const Target& target, const vector<Sample>& samples) {
    // Rank 384 poses, keep five distinct orientations, then refine each on
    // a denser sample. The search revisits roll after adjusting azimuth/elevation.
    vector<Score> coarse;
    for (int i = 0; i < 16; ++i) {
        for (float el : {-65.f, -32.f, 0.f, 18.f, 36.f, 65.f}) {
            for (float roll : {0.f, 90.f, -90.f, 180.f}) {
                coarse.push_back(evaluate(target, samples, {22.5f * i, el, roll, 4.f}, 2900));
            }
        }
    }
    std::sort(coarse.begin(), coarse.end());
    vector<Camera> seeds;
    for (const auto& candidate : coarse) {
        Basis p = candidate.camera.axes();
        bool distinct = true;
        for (const auto& seed : seeds) {
            Basis q = seed.axes();
            if (p.z.dot(q.z) > .88f && p.y.dot(q.y) > .85f) distinct = false;
        }
        if (distinct) seeds.push_back(candidate.camera);
        if (seeds.size() == 5) break;
    }

    Score best{1.e10f, {}};
    for (const Camera& seed : seeds) {
        auto current = evaluate(target, samples, seed);
        for (float step : {16.f, 8.f, 4.f, 2.f}) {
            for (auto axis : {&Camera::roll, &Camera::az, &Camera::el, &Camera::roll, &Camera::distance}) {
                Camera origin = current.camera;
                for (float sign : {-1.f, 1.f}) {
                    Camera candidate = origin;
                    if (axis == &Camera::distance) {
                        candidate.distance = std::clamp(origin.distance * (1.f + sign * step * .025f), 1.85f, 9.f);
                    } else {
                        candidate.*axis += step * sign;
                    }
                    current = std::min(current, evaluate(target, samples, candidate));
                }
            }
        }
        best = std::min(best, current);
    }
    return best.camera;
}
}  // namespace

int main() {
    try {
        Reader reader;
        auto target = readReference(reader);
        auto samples = sampleSurface(readScene(reader));
        Camera c = fit(target, samples);
        std::printf("{\"az\":%.2f,\"el\":%.2f,\"roll\":%.2f,\"distance\":%.6f}\n", c.az, c.el, c.roll, c.distance);
    } catch (const std::exception& error) {
        std::fprintf(stderr, "%s\n", error.what());
        return 1;
    }
}
