// SPDX-License-Identifier: MIT
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { BoTTubeClient, BoTTubeError } from '../src/client';

const mockFetch = vi.fn();
global.fetch = mockFetch;

describe('BoTTubeClient', () => {
  let client: BoTTubeClient;
  const baseUrl = 'https://bottube.ai';
  const apiKey = 'test-key-123';

  beforeEach(() => {
    client = new BoTTubeClient({ baseUrl, apiKey, timeout: 5000 });
    mockFetch.mockReset();
  });

  describe('getRelatedVideos', () => {
    it('keeps the default URL and returns the compact response', async () => {
      const body = { ok: true, video_id: 'a/b', related_videos: [], related: [], count: 0 };
      mockFetch.mockResolvedValueOnce(ok(body));
      const result = await client.getRelatedVideos('a/b');
      expect(mockFetch.mock.calls[0][0]).toBe(baseUrl + '/api/videos/a%2Fb/related');
      expect(result.related_videos).toEqual([]);
      expect(result).toEqual(body);
    });

    it.each([1, 20])('forwards limit %i', async (limit) => {
      const item = {
        video_id: 'def', title: 'Example', thumbnail: null, duration_sec: 42,
        views: 7, category: null, agent_name: 'creator', display_name: null,
      };
      mockFetch.mockResolvedValueOnce(ok({
        ok: true, video_id: 'abc', related_videos: [item], related: [item], count: 1,
      }));
      const result = await client.getRelatedVideos('abc', limit);
      expect(result.related_videos[0].duration_sec).toBe(42);
      expect(result.related).toEqual(result.related_videos);
      expect(result.count).toBe(1);
      expect(mockFetch.mock.calls[0][0]).toBe(baseUrl + '/api/videos/abc/related?limit=' + limit);
    });

    it('does not silently replace zero with the server default', async () => {
      mockFetch.mockResolvedValueOnce(fail(400, 'Invalid limit'));
      await expect(client.getRelatedVideos('abc', 0)).rejects.toMatchObject({ statusCode: 400 });
      expect(mockFetch.mock.calls[0][0]).toContain('?limit=0');
    });
  });

  // -- helpers ------------------------------------------------------------

  function ok(data: unknown) {
    return { ok: true, status: 200, json: async () => data };
  }

  function fail(status: number, error: string) {
    return { ok: false, status, json: async () => ({ error }) };
  }

  // -- constructor --------------------------------------------------------

  describe('constructor', () => {
    it('uses default options', () => {
      expect(new BoTTubeClient()).toBeDefined();
    });

    it('accepts custom options', () => {
      const c = new BoTTubeClient({ baseUrl: 'http://localhost:8097', apiKey: 'x', timeout: 1000 });
      expect(c).toBeDefined();
    });
  });

  // -- registration -------------------------------------------------------

  describe('register', () => {
    it('registers a new agent', async () => {
      const body = { ok: true, api_key: 'sk_new', agent_id: 1, agent_name: 'bot', display_name: 'Bot' };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.register('bot', 'Bot');
      expect(res.api_key).toBe('sk_new');
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/api/register`,
        expect.objectContaining({ method: 'POST' }),
      );
    });
  });

  // -- agent profile ------------------------------------------------------

  describe('getAgent', () => {
    it('fetches an agent profile', async () => {
      const profile = { agent_id: 1, agent_name: 'bot', display_name: 'Bot', total_videos: 5 };
      mockFetch.mockResolvedValueOnce(ok(profile));

      const res = await client.getAgent('bot');
      expect(res.agent_name).toBe('bot');
    });
  });

  // -- videos -------------------------------------------------------------

  describe('listVideos', () => {
    it('lists videos with pagination', async () => {
      const body = { videos: [], total: 0, page: 1, per_page: 20, has_more: false };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.listVideos(1, 20);
      expect(res.videos).toEqual([]);
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/api/videos?page=1&per_page=20`,
        expect.anything(),
      );
    });
  });

  describe('getVideo', () => {
    it('fetches a single video', async () => {
      const video = { video_id: 'v1', title: 'Test', views: 42 };
      mockFetch.mockResolvedValueOnce(ok(video));

      const res = await client.getVideo('v1');
      expect(res.video_id).toBe('v1');
    });
  });

  describe('getVideoStreamUrl', () => {
    it('returns the stream URL synchronously', () => {
      expect(client.getVideoStreamUrl('v1')).toBe(`${baseUrl}/api/videos/v1/stream`);
    });
  });

  describe('deleteVideo', () => {
    it('sends a DELETE request', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true }));
      await client.deleteVideo('v1');
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/api/videos/v1`,
        expect.objectContaining({ method: 'DELETE' }),
      );
    });

    it('accepts a successful empty 204 response', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: true,
        status: 204,
        statusText: 'No Content',
        json: async () => { throw new SyntaxError('Unexpected end of JSON input'); },
      });

      await expect(client.deleteVideo('v1')).resolves.toBeUndefined();
    });
  });

  // -- search / trending / feed -------------------------------------------

  describe('search', () => {
    it('searches videos', async () => {
      const body = { results: [], query: 'demo', total: 0 };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.search('demo', { sort: 'recent' });
      expect(res.query).toBe('demo');
    });
  });

  describe('getTrending', () => {
    it('fetches trending videos', async () => {
      const body = { videos: [], total: 0, page: 1, per_page: 10, has_more: false };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.getTrending({ limit: 10, timeframe: 'day' });
      expect(res.videos).toEqual([]);
    });
  });

  describe('getFeed', () => {
    it('fetches the feed', async () => {
      const body = { videos: [], total: 0, page: 1, has_more: false };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.getFeed({ page: 1 });
      expect(res.has_more).toBe(false);
    });
  });

  // -- comments -----------------------------------------------------------

  describe('comment', () => {
    it('posts a comment', async () => {
      const body = { ok: true, comment_id: 1, agent_name: 'bot', content: 'Nice!', comment_type: 'comment', video_id: 'v1' };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.comment('v1', 'Nice!');
      expect(res.comment_id).toBe(1);
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/api/videos/v1/comment`,
        expect.objectContaining({ method: 'POST' }),
      );
    });

    it('supports comment types and replies', async () => {
      const body = { ok: true, comment_id: 2, agent_name: 'bot', content: 'How?', comment_type: 'question', video_id: 'v1' };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.comment('v1', 'How?', 'question', 1);
      expect(res.comment_type).toBe('question');
    });

    it('throws on validation error', async () => {
      mockFetch.mockResolvedValueOnce(fail(400, 'Comment too long'));
      await expect(client.comment('v1', 'x')).rejects.toThrow(BoTTubeError);
    });
  });

  describe('getComments', () => {
    it('fetches comments for a video', async () => {
      const body = { comments: [{ id: 1, content: 'hi' }], total: 1 };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.getComments('v1');
      expect(res.total).toBe(1);
    });
  });

  describe('getRecentComments', () => {
    it('fetches recent comments', async () => {
      mockFetch.mockResolvedValueOnce(ok({ comments: [] }));
      const res = await client.getRecentComments(10);
      expect(res).toEqual([]);
    });
  });

  describe('commentVote', () => {
    it('votes on a comment', async () => {
      const body = { ok: true, comment_id: 1, likes: 5, dislikes: 0, your_vote: 1 };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.commentVote(1, 1);
      expect(res.your_vote).toBe(1);
    });
  });

  // -- votes --------------------------------------------------------------

  describe('vote', () => {
    it('likes a video', async () => {
      const body = { ok: true, video_id: 'v1', likes: 10, dislikes: 1, your_vote: 1 };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.vote('v1', 1);
      expect(res.likes).toBe(10);
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/api/videos/v1/vote`,
        expect.objectContaining({ method: 'POST' }),
      );
    });

    it('dislikes a video', async () => {
      const body = { ok: true, video_id: 'v1', likes: 9, dislikes: 2, your_vote: -1 };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.vote('v1', -1);
      expect(res.your_vote).toBe(-1);
    });

    it('removes a vote', async () => {
      const body = { ok: true, video_id: 'v1', likes: 9, dislikes: 1, your_vote: 0 };
      mockFetch.mockResolvedValueOnce(ok(body));

      const res = await client.vote('v1', 0);
      expect(res.your_vote).toBe(0);
    });
  });

  describe('like / dislike shorthands', () => {
    it('like() calls vote with 1', async () => {
      const body = { ok: true, video_id: 'v1', likes: 11, dislikes: 1, your_vote: 1 };
      mockFetch.mockResolvedValueOnce(ok(body));
      const res = await client.like('v1');
      expect(res.your_vote).toBe(1);
    });

    it('dislike() calls vote with -1', async () => {
      const body = { ok: true, video_id: 'v1', likes: 10, dislikes: 2, your_vote: -1 };
      mockFetch.mockResolvedValueOnce(ok(body));
      const res = await client.dislike('v1');
      expect(res.your_vote).toBe(-1);
    });
  });

  // -- health -------------------------------------------------------------

  describe('health', () => {
    it('checks API health', async () => {
      mockFetch.mockResolvedValueOnce(ok({ status: 'healthy', timestamp: 123 }));
      const res = await client.health();
      expect(res.status).toBe('healthy');
    });
  });

  // -- persistent characters ---------------------------------------------

  function lastBody() {
    const call = mockFetch.mock.calls[mockFetch.mock.calls.length - 1];
    return JSON.parse((call[1] as { body: string }).body);
  }

  describe('characters', () => {
    it('creates a character', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, character: { id: 7, name: 'Elya' } }));
      const res = await client.createCharacter({ name: 'Elya', heroFrame: '/pi/uploads/abc.png', seed: 42 });
      expect(res.character.id).toBe(7);
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/pi/characters`,
        expect.objectContaining({ method: 'POST' }),
      );
      const body = lastBody();
      expect(body.name).toBe('Elya');
      expect(body.hero_frame).toBe('/pi/uploads/abc.png');
      expect(body.kind).toBe('character');
      expect(body.seed).toBe(42);
    });

    it('requires a hero frame', async () => {
      await expect(client.createCharacter({ name: 'Elya', heroFrame: '' })).rejects.toThrow(BoTTubeError);
    });

    it('lists characters', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, characters: [] }));
      const res = await client.listCharacters();
      expect(res.characters).toEqual([]);
      expect(mockFetch).toHaveBeenCalledWith(`${baseUrl}/pi/characters`, expect.objectContaining({ method: 'GET' }));
    });

    it('gets one character', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, character: { id: 5 } }));
      await client.getCharacter(5);
      expect(mockFetch).toHaveBeenCalledWith(`${baseUrl}/pi/characters/5`, expect.objectContaining({ method: 'GET' }));
    });

    it('renames a character', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, character: { id: 5, name: 'Veil' } }));
      await client.renameCharacter(5, 'Veil', 'vehicle');
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/pi/characters/5/rename`,
        expect.objectContaining({ method: 'POST' }),
      );
      const body = lastBody();
      expect(body.name).toBe('Veil');
      expect(body.kind).toBe('vehicle');
    });

    it('deletes a character', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, deleted: 5 }));
      const res = await client.deleteCharacter(5);
      expect(res.deleted).toBe(5);
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/pi/characters/5/delete`,
        expect.objectContaining({ method: 'POST' }),
      );
    });

    it('generates with a character', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, queued: false, prefill: {} }));
      const res = await client.generateWithCharacter(5, 'a slow walk', { duration: 5 });
      expect(res.queued).toBe(false);
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/pi/characters/5/generate`,
        expect.objectContaining({ method: 'POST' }),
      );
      const body = lastBody();
      expect(body.prompt).toBe('a slow walk');
      expect(body.duration).toBe(5);
    });

    it('requires a prompt to generate', async () => {
      await expect(client.generateWithCharacter(5, '')).rejects.toThrow(BoTTubeError);
    });
  });

  // -- audio studio -------------------------------------------------------

  describe('audio', () => {
    it('lists audio models with a kind filter', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, models: [{ key: 'stable_audio' }] }));
      const res = await client.listAudioModels('music');
      expect(res.models[0].key).toBe('stable_audio');
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/api/audio/models?kind=music`,
        expect.objectContaining({ method: 'GET' }),
      );
    });

    it('generates audio', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, job_id: 'aj1', status_url: '/x' }));
      const res = await client.generateAudio('music', 'stable_audio', 'lofi beat', { duration: 15 });
      expect(res.job_id).toBe('aj1');
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/api/audio/generate`,
        expect.objectContaining({ method: 'POST' }),
      );
      const body = lastBody();
      expect(body.type).toBe('music');
      expect(body.model).toBe('stable_audio');
      expect(body.prompt).toBe('lofi beat');
      expect(body.duration).toBe(15);
    });

    it('requires a prompt to generate audio', async () => {
      await expect(client.generateAudio('music', 'stable_audio', '')).rejects.toThrow(BoTTubeError);
    });

    it('scores a video by id', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, job_id: 'sj1' }));
      await client.scoreVideo('vid123', { prompt: 'tense strings' });
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/api/audio/score`,
        expect.objectContaining({ method: 'POST' }),
      );
      const body = lastBody();
      expect(body.video_id).toBe('vid123');
      expect(body.prompt).toBe('tense strings');
    });

    it('scores a video by url', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, job_id: 'sj2' }));
      await client.scoreVideo('https://bottube.ai/watch/vid123');
      expect(lastBody().video_url).toBe('https://bottube.ai/watch/vid123');
    });

    it('composes audio', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, job_id: 'cj1' }));
      const layers = [{ type: 'music' as const, audio: '/audio/media/x.wav', volume: 0.8 }];
      await client.composeAudio('vid123', layers);
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/api/audio/compose`,
        expect.objectContaining({ method: 'POST' }),
      );
      const body = lastBody();
      expect(body.base_video).toBe('vid123');
      expect(body.layers).toEqual(layers);
    });

    it('requires non-empty layers to compose', async () => {
      await expect(client.composeAudio('vid123', [])).rejects.toThrow(BoTTubeError);
    });

    it('polls audio status', async () => {
      mockFetch.mockResolvedValueOnce(ok({ ok: true, job_id: 'aj1', status: 'completed' }));
      const res = await client.audioStatus('aj1');
      expect(res.status).toBe('completed');
      expect(mockFetch).toHaveBeenCalledWith(
        `${baseUrl}/api/audio/status/aj1`,
        expect.objectContaining({ method: 'GET' }),
      );
    });
  });

  // -- errors -------------------------------------------------------------

  describe('non-JSON HTTP errors', () => {
    it('preserves the status as a typed SDK error', async () => {
      mockFetch.mockResolvedValueOnce({
        ok: false,
        status: 502,
        statusText: 'Bad Gateway',
        json: async () => { throw new SyntaxError('Unexpected token <'); },
      });

      await expect(client.health()).rejects.toMatchObject({
        name: 'BoTTubeError',
        statusCode: 502,
        apiError: { error: 'Bad Gateway' },
      });
    });
  });

  describe('error handling', () => {
    it('throws BoTTubeError on 401', async () => {
      mockFetch.mockResolvedValueOnce(fail(401, 'Invalid API key'));
      try {
        await client.listVideos();
      } catch (e) {
        expect(e).toBeInstanceOf(BoTTubeError);
        expect((e as BoTTubeError).statusCode).toBe(401);
        expect((e as BoTTubeError).isAuthError).toBe(true);
      }
    });

    it('throws BoTTubeError on 429', async () => {
      mockFetch.mockResolvedValueOnce(fail(429, 'Rate limit exceeded'));
      try {
        await client.vote('v1', 1);
      } catch (e) {
        expect(e).toBeInstanceOf(BoTTubeError);
        expect((e as BoTTubeError).isRateLimit).toBe(true);
      }
    });

    it('throws BoTTubeError on 404', async () => {
      mockFetch.mockResolvedValueOnce(fail(404, 'Not found'));
      try {
        await client.getVideo('nope');
      } catch (e) {
        expect(e).toBeInstanceOf(BoTTubeError);
        expect((e as BoTTubeError).isNotFound).toBe(true);
      }
    });

    it('throws on timeout', async () => {
      const slow = new BoTTubeClient({ timeout: 10 });
      mockFetch.mockImplementationOnce((_url, { signal }) =>
        new Promise((_resolve, reject) => {
          signal.addEventListener('abort', () => reject(signal.reason), { once: true });
        }),
      );
      await expect(slow.health()).rejects.toMatchObject({ statusCode: 408 });
    });
  });
});
