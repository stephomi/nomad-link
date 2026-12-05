// SPDX-License-Identifier: MIT
// Nomad's post-processing as a Copernicus kernel: compose.frag then final.frag, ported line
// for line from Nomad's assets/shaders. Input and output are scene linear; Nomad's own
// display step (linear -> sRGB) is left to Houdini's display transform.
//
// mode: -1 plain sRGB clip (post on, tone off), 0 none, 1 kajiya, 2 agx, 3 aces,
//        4 khronos (Nomad's preview tonemap, used while its post-processing is off)
#bind layer src float4
#bind layer !&dst float4
#bind parm mode float
#bind parm exposure float
#bind parm saturation float
#bind parm contrast float
#bind parm chromatic float
#bind parm sharpen float
#bind parm scanline float
#bind parm spacing float
#bind parm grain float
#bind parm vigsize float
#bind parm vighard float
#bind parm vigcolor float3

static float lin2srgb(float v) { return v < 0.0031308f ? v * 12.92f : 1.055f * pow(v, 1.0f / 2.4f) - 0.055f; }
static float srgb2lin(float v) { return v < 0.04045f ? v * (1.0f / 12.92f) : pow((v + 0.055f) * (1.0f / 1.055f), 2.4f); }
static float3 lin2srgb3(float3 c) { return (float3)(lin2srgb(c.x), lin2srgb(c.y), lin2srgb(c.z)); }
static float3 srgb2lin3(float3 c) { return (float3)(srgb2lin(c.x), srgb2lin(c.y), srgb2lin(c.z)); }
static float lum(float3 c) { return dot(c, (float3)(0.2126f, 0.7152f, 0.0722f)); }
static float3 sat3(float3 c) { return clamp(c, 0.0f, 1.0f); }

static float3 toneKajiya(float3 col)
{
    float y = lum(col);
    float cb = dot(col, (float3)(-0.1146f, -0.3854f, 0.5f));
    float cr = dot(col, (float3)(0.5f, -0.4542f, -0.0458f));
    float bt = 1.0f - exp(-length((float2)(cb, cr)) * 2.4f);
    float desat = fmax(0.0f, (bt - 0.7f) * 0.8f);
    desat = desat * desat;
    float3 desat_col = mix(col, (float3)(y), desat);
    float tm_luma = 1.0f - exp(-y);
    float3 tm0 = col * fmax(0.0f, tm_luma / fmax(1e-5f, y));
    float3 tm1 = 1.0f - exp(-desat_col);
    return 0.97f * mix(tm0, tm1, bt * bt);
}

static float3 toneAgx(float3 col)
{
    col = (float3)(dot(col, (float3)(.842f, .0784f, .0792f)),
                   dot(col, (float3)(.0423f, .878f, .0792f)),
                   dot(col, (float3)(.0424f, .0784f, .879f)));
    col = clamp((log2(fmax(col, 1e-10f)) + 12.47393f) / 16.5f, 0.0f, 1.0f);
    col = .5f + .5f * sin(((-3.11f * col + 6.42f) * col - .378f) * col - 1.44f);
    return (float3)(dot(col, (float3)(1.2f, -.1f, -.1f)),
                    dot(col, (float3)(-.053f, 1.15f, -.1f)),
                    dot(col, (float3)(-.053f, -.1f, 1.15f)));
}

static float3 rrtOdtFit(float3 v)
{
    float3 a = v * (v + 0.0245786f) - 0.000090537f;
    float3 b = v * (0.983729f * v + 0.4329510f) + 0.238081f;
    return a / b;
}

static float3 toneAces(float3 c)
{
    c = (float3)(dot(c, (float3)(0.59719f, 0.35458f, 0.04823f)),
                 dot(c, (float3)(0.07600f, 0.90834f, 0.01566f)),
                 dot(c, (float3)(0.02840f, 0.13383f, 0.83777f)));
    c = rrtOdtFit(c);
    c = (float3)(dot(c, (float3)(1.60475f, -0.53108f, -0.07367f)),
                 dot(c, (float3)(-0.10208f, 1.10813f, -0.00605f)),
                 dot(c, (float3)(-0.00327f, -0.07276f, 1.07602f)));
    return sat3(c);
}

static float3 toneKhronos(float3 color)
{
    const float start = 0.8f - 0.04f;
    const float desaturation = 0.15f;
    float x = fmin(color.x, fmin(color.y, color.z));
    float offset = x < 0.08f ? x - 6.25f * x * x : 0.04f;
    color -= offset;
    float peak = fmax(color.x, fmax(color.y, color.z));
    if (peak < start) return color;
    float d = 1.0f - start;
    float newPeak = 1.0f - d * d / (peak + d - start);
    color *= newPeak / peak;
    float g = 1.0f - 1.0f / (desaturation * (peak - newPeak) + 1.0f);
    return mix(color, (float3)(newPeak), g);
}

// compose.frag: chromatic, tonemap (to sRGB), saturate, back to linear
static float3 compose(float3 color, int mode, float exposure, float saturation, float contrast)
{
    if (mode >= 0 && mode <= 3) {  // toneConfig runs only with Nomad's tone mapping on
        color *= exposure;
        color = mix((float3)(lum(color)), color, saturation);
        color = fmax((float3)(0.0f), color * (1.0f + contrast) - 0.5f * contrast);
    }
    if (mode == 1) color = lin2srgb3(toneKajiya(color));
    else if (mode == 2) color = toneAgx(color);
    else if (mode == 3) color = lin2srgb3(toneAces(color * (1.0f / 0.6f)));
    else if (mode == 4) color = lin2srgb3(toneKhronos(color));
    else color = lin2srgb3(color);
    return srgb2lin3(sat3(color));
}

@KERNEL
{
    int mode = (int)rint(@mode);
    float2 res = (float2)(@xres, @yres);
    float2 frag = (float2)(@ix, @iy) + 0.5f;
    float2 uv = frag / res;
    float4 src = @src.bufferIndex((int2)(@ix, @iy));

    float3 c[5];
    float2 taps[5] = {(float2)(0.0f, 0.0f), (float2)(-1.0f, -1.0f), (float2)(1.0f, 1.0f),
                      (float2)(1.0f, -1.0f), (float2)(-1.0f, 1.0f)};
    int count = @sharpen != 0.0f ? 5 : 1;
    for (int i = 0; i < count; i++) {
        float2 p = uv + taps[i] / res;
        float3 color;
        if (@chromatic != 0.0f) {
            float2 dist = p - 0.5f;
            float2 offset = dist * (@chromatic * 0.05f * length(dist));
            color.x = @src.bufferSample((p - offset) * res - 0.5f).x;
            color.y = @src.bufferSample(p * res - 0.5f).y;
            color.z = @src.bufferSample((p + offset) * res - 0.5f).z;
        } else {
            color = i == 0 ? src.xyz : @src.bufferSample(p * res - 0.5f).xyz;
        }
        c[i] = compose(color, mode, @exposure, @saturation, @contrast);
    }
    float3 color = c[0];
    if (count == 5)  // final.frag sharpen, in linear, over the composed image
        color = color + @sharpen * (4.0f * color - c[1] - c[2] - c[3] - c[4]);

    color = lin2srgb3(fmax(color, 0.0f));
    if (@scanline != 0.0f) {
        float spacing = uv.y * 1500.0f / fmax(@spacing, 1.0f);
        float2 sl = (float2)(sin(spacing), cos(spacing));
        color = color * (1.0f + (float3)(sl.x, sl.y, sl.x) * @scanline * 0.3f);
    }
    if (@grain != 0.0f) {  // pseudoRandom + triangle remap (grain.glsl)
        float3 p3 = (float3)(frag.x, frag.y, frag.x) * .1031f;
        p3 = p3 - floor(p3);
        p3 += dot(p3, (float3)(p3.y, p3.z, p3.x) + 19.19f);
        float n = (p3.x + p3.y) * p3.z;
        n = n - floor(n);
        float orig = n * 2.0f - 1.0f;
        n = orig * rsqrt(fabs(orig));
        n = fmax(-1.0f, n);
        n = n - sign(orig) + 0.5f;
        n = (n + 0.5f) * 0.5f;
        color = mix(color, color * (color + (1.0f - color) * 2.0f * n), @grain);
    }
    if (@vigsize != 0.0f) {
        float2 lens = (float2)(2.0f - @vigsize - @vighard, @vighard - @vigsize);
        lens.y = fmin(lens.y, lens.x - 1e-4f);
        float t = clamp((length(uv - 0.5f) - lens.x) / (lens.y - lens.x), 0.0f, 1.0f);
        float factor = t * t * (3.0f - 2.0f * t);
        color = mix(lin2srgb3(@vigcolor), color, factor);
    }
    @dst.set((float4)(srgb2lin3(sat3(color)), src.w));
}
