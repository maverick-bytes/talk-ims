/*
 * Offers G.722 to calls in FreeSWITCH, using the G.722 code of libspandsp. UniFi Talk ships that
 * library with its FreeSWITCH, but not mod_spandsp, the module that normally does this.
 *
 * Also lets Opus calls from apps such as MicroSIP through, see parse_opus_settings.
 *
 * SPDX-License-Identifier: MPL-1.1
 */

#include <switch.h>
#include <spandsp/telephony.h>
#include <spandsp/g722.h>

SWITCH_MODULE_LOAD_FUNCTION(mod_g722_load);
SWITCH_MODULE_DEFINITION(mod_g722, mod_g722_load, NULL, NULL);

/* talk_ims.py looks for this to see whether the module fits the gateway. */
__attribute__((used)) static const char made_for[] = "made for FreeSWITCH " MADE_FOR;

typedef struct {
	g722_encode_state_t *encoder;
	g722_decode_state_t *decoder;
} g722_t;

static switch_status_t g722_init(switch_codec_t *codec, switch_codec_flag_t flags, const switch_codec_settings_t *settings)
{
	g722_t *g722;

	if (!(flags & (SWITCH_CODEC_FLAG_ENCODE | SWITCH_CODEC_FLAG_DECODE)) ||
		!(g722 = switch_core_alloc(codec->memory_pool, sizeof(*g722)))) {
		return SWITCH_STATUS_FALSE;
	}
	if (flags & SWITCH_CODEC_FLAG_ENCODE) {
		g722->encoder = g722_encode_init(NULL, 64000, G722_PACKED);
	}
	if (flags & SWITCH_CODEC_FLAG_DECODE) {
		g722->decoder = g722_decode_init(NULL, 64000, G722_PACKED);
	}
	codec->private_info = g722;
	return SWITCH_STATUS_SUCCESS;
}

static switch_status_t g722_to_wire(switch_codec_t *codec, switch_codec_t *other, void *pcm, uint32_t pcm_len, uint32_t pcm_rate,
									void *wire, uint32_t *wire_len, uint32_t *wire_rate, unsigned int *flag)
{
	g722_t *g722 = codec->private_info;

	if (!g722 || !g722->encoder) {
		return SWITCH_STATUS_FALSE;
	}
	*wire_len = g722_encode(g722->encoder, wire, pcm, pcm_len / 2);
	return SWITCH_STATUS_SUCCESS;
}

static switch_status_t g722_from_wire(switch_codec_t *codec, switch_codec_t *other, void *wire, uint32_t wire_len, uint32_t wire_rate,
									  void *pcm, uint32_t *pcm_len, uint32_t *pcm_rate, unsigned int *flag)
{
	g722_t *g722 = codec->private_info;

	if (!g722 || !g722->decoder) {
		return SWITCH_STATUS_FALSE;
	}
	*pcm_len = 2 * g722_decode(g722->decoder, pcm, wire, wire_len);
	return SWITCH_STATUS_SUCCESS;
}

static switch_status_t g722_destroy(switch_codec_t *codec)
{
	g722_t *g722 = codec->private_info;

	codec->private_info = NULL;
	if (g722 && g722->encoder) {
		g722_encode_free(g722->encoder);
	}
	if (g722 && g722->decoder) {
		g722_decode_free(g722->decoder);
	}
	return SWITCH_STATUS_SUCCESS;
}

static switch_core_codec_fmtp_parse_func_t original_parse_opus_settings;

/*
 * Many SIP apps announce that they record at less than 48 kHz. FreeSWITCH then only accepts Opus if
 * it is the first codec on its own list. The announcement is just a hint, any Opus decoder plays
 * what they send, so it is left out here.
 */
static switch_status_t parse_opus_settings(const char *fmtp, switch_codec_fmtp_t *settings)
{
	switch_status_t status = original_parse_opus_settings(fmtp, settings);

	settings->actual_samples_per_second = 0;
	return status;
}

SWITCH_MODULE_LOAD_FUNCTION(mod_g722_load)
{
	switch_codec_interface_t *codec_interface, *opus;
	int count;

	*module_interface = switch_loadable_module_create_module_interface(pool, modname);
	SWITCH_ADD_CODEC(codec_interface, "G.722");

	/* 10 to 60 ms per packet. The RTP clock runs at 8 kHz although the sound has 16 kHz (RFC 3551). */
	for (count = 6; count > 0; count--) {
		switch_core_codec_add_implementation(pool, codec_interface, SWITCH_CODEC_TYPE_AUDIO, 9, "G722", NULL,
											 8000, 16000, 64000, 10000 * count, 80 * count, 320 * count, 80 * count, 1, 80 * count,
											 g722_init, g722_to_wire, g722_from_wire, g722_destroy);
	}

	if ((opus = switch_loadable_module_get_codec_interface("OPUS", NULL))) {
		original_parse_opus_settings = opus->parse_fmtp;
		opus->parse_fmtp = parse_opus_settings;
		UNPROTECT_INTERFACE(opus);
	}
	return SWITCH_STATUS_NOUNLOAD;
}
