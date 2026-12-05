// SPDX-License-Identifier: MIT
// Nomad's composer/bloomExtract.frag: what passes the threshold, scaled by how far over.
#bind layer src float4
#bind layer !&dst float4
#bind parm threshold float

@KERNEL
{
    float4 c = @src.bufferIndex((int2)(@ix, @iy));
    float m = clamp(fmax(c.x, fmax(c.y, c.z)) - @threshold, 0.0f, 5.0f);
    @dst.set((float4)(clamp(c.xyz * m, 0.0f, 5.0f), 1.0f));
}
