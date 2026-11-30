"""Player.play start index (0 is the first track) and Player.previous (serialised with next)."""
import threading
from unittest import TestCase
from unittest.mock import Mock, patch

from bot import errors
from bot.player.enums import Mode
from tests.player_factory import make_player, make_track


def tracks(count=4):
    return [make_track(f"p{i:02d}") for i in range(count)]


class PlayStartIndexTests(TestCase):
    def play(self, mode, **kwargs):
        player = make_player(1, mode=mode)
        listing = tracks()
        player.play(listing, **kwargs)
        return player, listing

    def test_none_with_random_mode_shuffles(self):
        with patch("bot.player.random.shuffle", side_effect=lambda items: items.reverse()):
            player, listing = self.play(Mode.Random)
        self.assertEqual(player._index_list, [3, 2, 1, 0])
        self.assertEqual(player.track_index, 3)  # the first of the shuffled order
        self.assertIs(player.track, listing[3])

    def test_zero_with_random_mode_is_the_first_track_not_a_shuffle(self):
        with patch("bot.player.random.shuffle") as shuffle:
            player, listing = self.play(Mode.Random, start_track_index=0)
        shuffle.assert_not_called()
        self.assertEqual(player.track_index, 0)
        self.assertIs(player.track, listing[0])

    def test_zero_in_the_normal_mode(self):
        player, listing = self.play(Mode.TrackList, start_track_index=0)
        self.assertEqual(player.track_index, 0)
        self.assertIs(player.track, listing[0])

    def test_none_in_the_normal_mode_starts_at_the_first_track(self):
        player, listing = self.play(Mode.TrackList)
        self.assertEqual(player.track_index, 0)

    def test_one_is_the_second_track(self):
        for mode in (Mode.TrackList, Mode.Random):
            with self.subTest(mode=mode):
                player, listing = self.play(mode, start_track_index=1)
                self.assertEqual(player.track_index, 1)
                self.assertIs(player.track, listing[1])

    def test_recents_with_index_zero(self):
        # RecentsCommand: play(list(reversed(recents)), start_track_index=int(arg) - 1) for "1"
        player = make_player(1, mode=Mode.Random)
        recents = list(reversed(tracks(3)))
        player.play(recents, start_track_index=0)
        self.assertIs(player.track, recents[0])

    def test_favorites_with_index_zero(self):
        player = make_player(1, mode=Mode.Random)
        favorites = tracks(3)
        player.play(favorites, start_track_index=0)
        self.assertIs(player.track, favorites[0])
        self.assertEqual(player.track_index, 0)

    def test_an_index_outside_the_list_changes_nothing(self):
        player = make_player(2)
        before = (player.track_list, player.track, player.track_index, player._session_generation)
        with self.assertRaises(IndexError):
            player.play(tracks(3), start_track_index=5)
        self.assertEqual((player.track_list, player.track, player.track_index, player._session_generation), before)
        player._play.assert_not_called()

    def test_an_empty_list_raises_index_error_in_every_mode(self):
        for mode in (Mode.TrackList, Mode.Random):
            with self.subTest(mode=mode):
                with self.assertRaises(IndexError):
                    make_player(1, mode=mode).play([])

    def test_playing_a_list_starts_a_new_session(self):
        player = make_player(1)
        generation = player.autoplay_generation()
        player.play(tracks(2))
        self.assertEqual(player.autoplay_generation(), generation + 1)
        player.autoplay_gate.cancel.assert_called()


class PreviousTests(TestCase):
    def test_previous_moves_back_one_track(self):
        player = make_player(4, index=2)
        player.previous()
        self.assertEqual(player.track_index, 1)

    def test_previous_on_the_first_track_has_no_previous(self):
        player = make_player(4, index=0)
        with self.assertRaises(errors.NoPreviousTrackError):
            player.previous()

    def test_repeat_track_list_wraps_to_the_last_track(self):
        player = make_player(4, index=0, mode=Mode.RepeatTrackList)
        player.previous()
        self.assertEqual(player.track_index, 3)

    def test_a_manual_previous_in_repeat_track_mode_still_moves_back(self):
        # RepeatTrack only repeats a track that ENDS by itself; the user can still go back.
        player = make_player(4, index=2, mode=Mode.RepeatTrack)
        player.previous()
        self.assertEqual(player.track_index, 1)
        player = make_player(4, index=0, mode=Mode.RepeatTrack)
        with self.assertRaises(errors.NoPreviousTrackError):
            player.previous()

    def test_random_mode_follows_the_shuffled_order(self):
        player = make_player(4, index=2, mode=Mode.Random)
        player._index_list = [3, 0, 2, 1]
        player.previous()
        self.assertEqual(player.track_index, 0)
        player.track_index = 3
        player.track = player.track_list[3]
        player.previous()  # first of the shuffled order: wraps to the last one
        self.assertEqual(player.track_index, 1)

    def test_the_automatic_repeat_track_end_is_unchanged(self):
        player = make_player(3, index=1, mode=Mode.RepeatTrack)
        player._advance_after_track_end()
        self.assertEqual(player.track_index, 1)
        player._play.assert_called_once()

    def test_previous_and_next_never_change_the_index_at_the_same_time(self):
        player = make_player(6, index=3)
        inside = []
        overlap = []
        gate = threading.Event()

        def slow_play(*args, **kwargs):
            inside.append(threading.current_thread().name)
            if len(inside) > 1 and not gate.is_set():
                overlap.append(True)
            threading.Event().wait(0.1)  # a track URL being resolved
            inside.pop()

        player._play = Mock(side_effect=slow_play)
        threads = [
            threading.Thread(target=player.previous, name="previous"),
            threading.Thread(target=player.next, name="next"),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(overlap, [])
        # one went back, the other forward, one after the other: back where it started
        self.assertEqual(player.track_index, 3)

    def test_previous_holds_the_navigation_lock(self):
        player = make_player(3, index=1)
        held = []
        original = player._play

        def check(*args, **kwargs):
            # the lock is an RLock: another thread can only take it if this one released it
            result = []
            thread = threading.Thread(target=lambda: result.append(player._navigation_lock.acquire(timeout=0.05)))
            thread.start()
            thread.join()
            held.append(not result[0])

        player._play = Mock(side_effect=check)
        player.previous()
        self.assertEqual(held, [True])
