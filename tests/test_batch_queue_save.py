# -*- coding: utf-8 -*-
"""
#782: adding a directory to the queue slowed to a crawl as the queue grew.

Every file added rebuilt the queue panel, and each rebuild serialized and saved the whole queue (O(N) per file,
O(N^2) per batch). During a batch load the saves are held and the queue is saved once at the end.
"""

from unittest import mock

from fastflix.widgets.main_video_load import VideoLoadMixin
from fastflix.widgets.panels.queue_panel import EncodingQueue


def test_queue_save_is_skipped_while_deferred():
    queue = mock.MagicMock()
    with mock.patch("fastflix.widgets.panels.queue_panel.save_queue_async") as save_async:
        queue.defer_save = True
        EncodingQueue.save(queue)
        save_async.assert_not_called()

        queue.defer_save = False
        EncodingQueue.save(queue)
        save_async.assert_called_once_with(
            queue.app.fastflix.conversion_list, queue.app.fastflix.queue_path, queue.app.fastflix.config
        )


def _batch_main(paths_added):
    main = mock.MagicMock()
    main.app.fastflix.current_video = None
    queue = main.video_options.queue
    queue.defer_save = False
    deferred_during_add = []

    def add_to_queue():
        deferred_during_add.append(queue.defer_save)
        paths_added.append(main.input_video)
        return True

    main.add_to_queue.side_effect = add_to_queue

    def run_tasks(tasks, **_):
        task = tasks[0]
        task.command(signal=mock.MagicMock(), stop_signal=mock.MagicMock(), **task.kwargs)

    main.container.status_bar.run_tasks.side_effect = run_tasks
    return main, queue, deferred_during_add


def test_open_many_saves_queue_once_after_batch():
    added = []
    main, queue, deferred_during_add = _batch_main(added)

    VideoLoadMixin.open_many(main, ["a.mkv", "b.mkv", "c.mkv"])

    assert added == ["a.mkv", "b.mkv", "c.mkv"]
    assert deferred_during_add == [True, True, True]
    assert queue.defer_save is False
    queue.save.assert_called_once_with()


def test_open_many_saves_queue_even_if_batch_fails():
    main, queue, _ = _batch_main([])
    main.container.status_bar.run_tasks.side_effect = RuntimeError("boom")

    try:
        VideoLoadMixin.open_many(main, ["a.mkv"])
    except RuntimeError:
        pass

    assert queue.defer_save is False
    queue.save.assert_called_once_with()
