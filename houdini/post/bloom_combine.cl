// SPDX-License-Identifier: MIT
// Nomad's composer/bloom.glsl + bloomCombine.frag. The mips m0..m8 are Nomad's bloomBlur
// levels rebuilt from stock Resample + Blur COPs (build_hda.py) and upsampled bilinearly,
// as textureLod would. Nomad makes max(floor(log2(min(w, h) / 2)), 3) - 2 levels
// (Composer::addGaussian) and samples five lods spread over them; levels it would not
// have get no weight.
#bind layer src float4
#bind layer m0 float4
#bind layer m1 float4
#bind layer m2 float4
#bind layer m3 float4
#bind layer m4 float4
#bind layer m5 float4
#bind layer m6 float4
#bind layer m7 float4
#bind layer m8 float4
#bind layer !&dst float4
#bind parm intensity float
#bind parm radius float
#bind parm bloomcolor float3

@KERNEL
{
    int2 p = (int2)(@ix, @iy);
    float4 src = @src.bufferIndex(p);
    int levels = max((int)floor(log2((float)min(@xres, @yres) / 2.0f)), 3) - 2;
    levels = min(levels, 9);
    float lod = (float)(levels - 1);
    float w[9];
    for (int i = 0; i < 9; i++) w[i] = 0.0f;
    float taps[5] = {0.9f, 0.7f, 0.5f, 0.3f, 0.1f};
    for (int k = 0; k < 5; k++) {
        float l = 0.25f * (float)k * lod;
        int m0 = (int)floor(l);
        float f = l - (float)m0;
        int m1 = min(m0 + 1, levels - 1);
        float weight = mix(taps[k], 1.0f - taps[k], @radius);  // getRadiusFactored
        w[m0] += weight * (1.0f - f);
        w[m1] += weight * f;
    }
    float3 bloom = (float3)(0.0f);
    bloom += w[0] * @m0.bufferIndex(p).xyz;
    bloom += w[1] * @m1.bufferIndex(p).xyz;
    bloom += w[2] * @m2.bufferIndex(p).xyz;
    bloom += w[3] * @m3.bufferIndex(p).xyz;
    bloom += w[4] * @m4.bufferIndex(p).xyz;
    bloom += w[5] * @m5.bufferIndex(p).xyz;
    bloom += w[6] * @m6.bufferIndex(p).xyz;
    bloom += w[7] * @m7.bufferIndex(p).xyz;
    bloom += w[8] * @m8.bufferIndex(p).xyz;
    @dst.set((float4)(src.xyz + bloom * @bloomcolor * @intensity, src.w));
}
