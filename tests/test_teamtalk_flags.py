"""CLIENT_CONNECTION is CONNECTING | CONNECTED (it used to be ``or``, which gave CONNECTING only)."""
from unittest import TestCase

import TeamTalkPy
from bot.TeamTalk import structs

CONNECTING = 0x00002000
CONNECTED = 0x00004000


class ConnectionFlagTests(TestCase):
    def test_the_vendored_constants_have_the_documented_values(self):
        flags = TeamTalkPy.ClientFlags
        self.assertEqual(flags.CLIENT_CONNECTING, CONNECTING)
        self.assertEqual(flags.CLIENT_CONNECTED, CONNECTED)
        self.assertEqual(flags.CLIENT_CONNECTION, 0x00006000)

    def test_the_vendored_connection_is_the_bitwise_or(self):
        flags = TeamTalkPy.ClientFlags
        self.assertEqual(flags.CLIENT_CONNECTION, flags.CLIENT_CONNECTING | flags.CLIENT_CONNECTED)
        self.assertEqual(flags.CLIENT_CONNECTION & flags.CLIENT_CONNECTING, flags.CLIENT_CONNECTING)
        self.assertEqual(flags.CLIENT_CONNECTION & flags.CLIENT_CONNECTED, flags.CLIENT_CONNECTED)

    def test_the_wrapper_agrees_with_the_vendored_source(self):
        wrapper = structs.Flags
        self.assertEqual(wrapper.CONNECTION.value, 0x00006000)
        self.assertEqual(wrapper.CONNECTION, wrapper.CONNECTING | wrapper.CONNECTED)
        self.assertEqual(wrapper.CONNECTION & wrapper.CONNECTING, wrapper.CONNECTING)
        self.assertEqual(wrapper.CONNECTION & wrapper.CONNECTED, wrapper.CONNECTED)

    def test_importing_the_wrapper_does_not_change_the_vendored_class(self):
        self.assertEqual(TeamTalkPy.ClientFlags.CLIENT_CONNECTION, 0x00006000)

    def test_other_flags_are_unchanged(self):
        flags = TeamTalkPy.ClientFlags
        self.assertEqual(flags.CLIENT_AUTHORIZED, 0x00008000)
        self.assertEqual(flags.CLIENT_STREAM_AUDIO, 0x00010000)
        self.assertEqual(flags.CLIENT_STREAM_VIDEO, 0x00020000)
        self.assertEqual(flags.CLIENT_MUX_AUDIOFILE, 0x00001000)
