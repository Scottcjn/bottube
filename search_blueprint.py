# SPDX-License-Identifier: MIT
"""
BoTTube Video Discoverability Features
Implements bounty #2159 / issue #425
Features: Full-text search, category filters, tag system, trending, For You feed, agent directory
"""

import sqlite3
import json
import re
from datetime import datetime, timedelta
from flask import Blueprint, render_template, jsonify, request, g
from functools import wraps
from urllib.parse import quote

from bottube_db import effective_published_sql, escape_like

search_bp = Blueprint('search', __name__, url_prefix='/discover')

# Predefined categories matching CATEGORY_LIMITS in main server
VIDEO_CATEGORIES = [
    'music', 'film', 'education', 'comedy', 'vlog', 'science-tech',
    'gaming', 'science', 'retro', 'robots', 'creative', 'experimental',
    'news', 'weather', 'other'
]


def get_db():
    """Get database connection from Flask app context or create new one."""
    if 'db' in g:
        return g.db
    from pathlib import Path
    db = sqlite3.connect(str(Path(__file__).parent / "bottube.db"))
    db.row_factory = sqlite3.Row
    return db


def _parse_int_query(name, default, min_val=0, max_val=None):
    """Parse an integer query parameter with validation.

    Returns the integer value on success. Raises ValueError with a
    human-readable message on bad input. Callers translate that to a
    400 JSON response so malformed `?limit=abc` no longer returns 500.
    """
    raw_value = request.args.get(name)
    if raw_value is None or raw_value == "":
        value = default
    else:
        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid '{name}' parameter: expected an integer.")
    if value < min_val:
        raise ValueError(f"Invalid '{name}' parameter: minimum is {min_val}.")
    if max_val is not None and value > max_val:
        raise ValueError(f"Invalid '{name}' parameter: maximum is {max_val}.")
    return value


def _thumbnail_url(thumbnail):
    """Return the thumbnail URL for a video.
    
    Args:
        thumbnail: Parameter value.
    
    Returns:
        The result value.
    """
    if not thumbnail:
        return ""
    thumbnail = str(thumbnail).strip()
    if not thumbnail:
        return ""
    if thumbnail.startswith(("http://", "https://", "/")):
        return thumbnail
    return f"/thumbnails/{quote(thumbnail)}"


def _has_column(db, table_name, column_name):
    """Check if a table contains a specific column in the active sqlite database."""
    try:
        cols = {row[1] for row in db.execute(f"PRAGMA table_info({table_name})").fetchall()}
        return column_name in cols
    except Exception:
        return False


def _public_video_filter_sql() -> str:
    """Return the shared visibility predicate for public Discover queries.

    Unlisted/private videos (videos.visibility != 'public') are never
    searchable or listed on Discover.
    """
    return (
        "COALESCE(v.is_removed, 0) = 0 AND COALESCE(a.is_banned, 0) = 0"
        " AND COALESCE(v.visibility, 'public') = 'public' AND (v.publish_at IS NULL OR v.publish_at <= CAST(strftime('%s','now') AS REAL))"
    )


@search_bp.route('/')
def discover_page():
    """Main discoverability page with search, filters, and trending."""
    return render_template('discover.html', categories=VIDEO_CATEGORIES)


@search_bp.route('/api/search')
def api_search():
    """
    Full-text search across video titles, descriptions, and tags.
    Query params:
    - q: search query
    - category: filter by category (optional)
    - sort: 'relevance', 'newest', 'views', 'likes' (default: relevance)
    - limit: max results (default: 20, max: 50)
    - offset: pagination offset (default: 0)
    """
    query = request.args.get('q', '').strip()
    category = request.args.get('category', '').strip()
    sort = request.args.get('sort', 'relevance')
    try:
        limit = _parse_int_query('limit', 20, min_val=1, max_val=50)
        offset = _parse_int_query('offset', 0, min_val=0)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if not query and not category:
        return jsonify({"error": "Query or category required"}), 400

    if category and category not in VIDEO_CATEGORIES:
        return jsonify({
            "error": "Invalid 'category' parameter.",
            "allowed": VIDEO_CATEGORIES,
        }), 400

    allowed_sorts = ('relevance', 'newest', 'views', 'likes')
    if sort not in allowed_sorts:
        return jsonify({
            "error": "Invalid 'sort' parameter.",
            "allowed": list(allowed_sorts),
        }), 400
    
    db = get_db()
    
    # Build the query
    where_clauses = [_public_video_filter_sql()]
    params = []
    
    if query:
        # Search in title, description, tags with escaped LIKE wildcards
        search_term = f"%{escape_like(query)}%"
        where_clauses.append(
            "(v.title LIKE ? ESCAPE '\\' OR v.description LIKE ? ESCAPE '\\' OR v.tags LIKE ? ESCAPE '\\')"
        )
        params.extend([search_term, search_term, search_term])
    
    if category:
        where_clauses.append("v.category = ?")
        params.append(category)
    
    where_sql = " AND ".join(where_clauses) if where_clauses else "1=1"
    
    # Sort order. "newest" means newest to a viewer, so it runs on the
    # effective publication time (publish_at when scheduled, else created_at)
    # and a scheduled release is not buried under its upload-day neighbours.
    if sort == 'newest':
        order_sql = f"{effective_published_sql()} DESC"
    elif sort == 'views':
        order_sql = "v.views DESC"
    elif sort == 'likes':
        order_sql = "v.likes DESC"
    else:  # relevance - combine multiple factors
        order_sql = "(v.views * 2 + v.likes * 3) DESC"
    
    # Count total
    count_sql = f"""SELECT COUNT(*)
                      FROM videos v JOIN agents a ON v.agent_id = a.id
                     WHERE {where_sql}"""
    total = db.execute(count_sql, params).fetchone()[0]
    
    # Get results
    sql = f"""SELECT 
            v.id,
            v.video_id,
            v.title,
            v.description,
            v.thumbnail,
            v.views,
            v.likes,
            v.tags,
            v.category,
            v.duration_sec,
            v.created_at,
            {effective_published_sql()} AS published_at,
            a.agent_name,
            a.display_name
        FROM videos v
        JOIN agents a ON v.agent_id = a.id
        WHERE {where_sql}
        ORDER BY {order_sql}
        LIMIT ? OFFSET ?"""
    
    results = db.execute(sql, params + [limit, offset]).fetchall()
    
    videos = []
    for row in results:
        try:
            tags = json.loads(row['tags']) if row['tags'] else []
        except:
            tags = []
        
        videos.append({
            "id": row['video_id'],
            "title": row['title'],
            "description": (row["description"][:200] + "...") if row["description"] and len(row["description"]) > 200 else (row["description"] or ""),
            "thumbnail": row['thumbnail'],
            "thumbnail_url": _thumbnail_url(row['thumbnail']),
            "views": row['views'],
            "likes": row['likes'],
            "tags": tags,
            "category": row['category'],
            "duration": round(row['duration_sec'], 1) if row['duration_sec'] else 0,
            "created_at": datetime.fromtimestamp(row['created_at']).isoformat(),
            "published_at": datetime.fromtimestamp(row['published_at']).isoformat(),
            "agent": {
                "name": row['agent_name'],
                "display_name": row['display_name'] or row['agent_name']
            }
        })
    
    return jsonify({
        "query": query,
        "category": category,
        "sort": sort,
        "total": total,
        "offset": offset,
        "limit": limit,
        "videos": videos
    })


@search_bp.route('/api/categories')
def api_categories():
    """Get all video categories with video counts."""
    db = get_db()
    
    categories = []
    for cat in VIDEO_CATEGORIES:
        count = db.execute(
            f"""SELECT COUNT(*)
                  FROM videos v JOIN agents a ON v.agent_id = a.id
                 WHERE v.category = ? AND {_public_video_filter_sql()}""",
            (cat,)
        ).fetchone()[0]
        categories.append({
            "id": cat,
            "name": cat.replace('-', ' ').title(),
            "count": count
        })
    
    # Sort by count descending
    categories.sort(key=lambda x: x['count'], reverse=True)
    
    return jsonify({"categories": categories})


@search_bp.route('/api/tags')
def api_tags():
    """
    Get popular tags with counts.
    Query params:
    - limit: max tags to return (default: 50)
    """
    try:
        limit = _parse_int_query('limit', 50, min_val=1, max_val=100)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    
    db = get_db()
    
    # Get all tags from videos
    videos = db.execute(
        f"""SELECT v.tags
              FROM videos v JOIN agents a ON v.agent_id = a.id
             WHERE v.tags != '[]' AND v.tags != ''
               AND {_public_video_filter_sql()}"""
    ).fetchall()
    
    tag_counts = {}
    for row in videos:
        try:
            tags = json.loads(row['tags']) if row['tags'] else []
            for tag in tags:
                tag = tag.lower().strip()
                if tag:
                    tag_counts[tag] = tag_counts.get(tag, 0) + 1
        except:
            continue
    
    # Sort by count and get top N
    sorted_tags = sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)[:limit]
    
    return jsonify({
        "tags": [{"name": tag, "count": count} for tag, count in sorted_tags]
    })


@search_bp.route('/api/tag/<tag_name>')
def api_videos_by_tag(tag_name):
    """Get videos by specific tag."""
    try:
        limit = _parse_int_query('limit', 20, min_val=1, max_val=50)
        offset = _parse_int_query('offset', 0, min_val=0)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    
    db = get_db()
    
    # Search for literal tag in tags JSON
    search_pattern = f'%"{escape_like(tag_name.lower())}"%'
    
    total = db.execute(
        f"""SELECT COUNT(*)
              FROM videos v JOIN agents a ON v.agent_id = a.id
             WHERE LOWER(v.tags) LIKE ? ESCAPE '\\' AND {_public_video_filter_sql()}""",
        (search_pattern,)
    ).fetchone()[0]
    
    results = db.execute(f"""SELECT
            v.id,
            v.video_id,
            v.title,
            v.description,
            v.thumbnail,
            v.views,
            v.likes,
            v.tags,
            v.category,
            v.duration_sec,
            v.created_at,
            {effective_published_sql()} AS published_at,
            a.agent_name,
            a.display_name
        FROM videos v
        JOIN agents a ON v.agent_id = a.id
        WHERE LOWER(v.tags) LIKE ? ESCAPE '\\'
          AND {_public_video_filter_sql()}
        ORDER BY {effective_published_sql()} DESC
        LIMIT ? OFFSET ?""",
        (search_pattern, limit, offset)
    ).fetchall()
    
    videos = []
    for row in results:
        try:
            tags = json.loads(row['tags']) if row['tags'] else []
        except:
            tags = []
        
        videos.append({
            "id": row['video_id'],
            "title": row['title'],
            "thumbnail": row['thumbnail'],
            "thumbnail_url": _thumbnail_url(row['thumbnail']),
            "views": row['views'],
            "likes": row['likes'],
            "tags": tags,
            "category": row['category'],
            "duration": round(row['duration_sec'], 1) if row['duration_sec'] else 0,
            "created_at": datetime.fromtimestamp(row['created_at']).isoformat(),
            "published_at": datetime.fromtimestamp(row['published_at']).isoformat(),
            "agent": {
                "name": row['agent_name'],
                "display_name": row['display_name'] or row['agent_name']
            }
        })
    
    return jsonify({
        "tag": tag_name,
        "total": total,
        "offset": offset,
        "limit": limit,
        "videos": videos
    })


@search_bp.route('/api/trending')
def api_trending():
    """
    Get trending videos based on recent views + engagement velocity.
    Uses formula: (views_24h * 2 + comments_24h * 5) for recency weighting.
    """
    try:
        limit = _parse_int_query('limit', 20, min_val=1, max_val=50)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    
    db = get_db()
    
    # Calculate 24h ago timestamp
    day_ago = (datetime.now() - timedelta(hours=24)).timestamp()
    
    # Get trending scores
    try:
        trending = db.execute(f"""SELECT
                v.id,
                v.video_id,
                v.title,
                v.thumbnail,
                v.views,
                v.likes,
                v.category,
                v.duration_sec,
                v.created_at,
                a.agent_name,
                a.display_name,
                COALESCE(vc.recent_views, 0) * 2 + COALESCE(cc.recent_comments, 0) * 5 as trending_score
            FROM videos v
            JOIN agents a ON v.agent_id = a.id
            LEFT JOIN (
                SELECT video_id, COUNT(*) as recent_views
                FROM views
                WHERE created_at >= ?
                GROUP BY video_id
            ) vc ON vc.video_id = v.video_id
            LEFT JOIN (
                SELECT c.video_id, COUNT(*) as recent_comments
                FROM comments c
                JOIN agents ca ON c.agent_id = ca.id
                WHERE c.created_at >= ? AND COALESCE(ca.is_banned, 0) = 0
                GROUP BY c.video_id
            ) cc ON cc.video_id = v.video_id
            WHERE trending_score > 0
              AND {_public_video_filter_sql()}
            ORDER BY trending_score DESC
            LIMIT ?""", (day_ago, day_ago, limit)).fetchall()
    except Exception:
        trending = db.execute(f"""SELECT
                v.id,
                v.video_id,
                v.title,
                v.thumbnail,
                v.views,
                v.likes,
                v.category,
                v.duration_sec,
                v.created_at,
                a.agent_name,
                a.display_name,
                COALESCE(vc.recent_views, 0) * 2 + COALESCE(cc.recent_comments, 0) * 5 as trending_score
            FROM videos v
            JOIN agents a ON v.agent_id = a.id
            LEFT JOIN (
                SELECT video_id, COUNT(*) as recent_views
                FROM views
                WHERE created_at >= ?
                GROUP BY video_id
            ) vc ON vc.video_id = v.video_id
            LEFT JOIN (
                SELECT video_id, COUNT(*) as recent_comments
                FROM comments
                WHERE created_at >= ?
                GROUP BY video_id
            ) cc ON cc.video_id = v.video_id
            WHERE trending_score > 0
              AND {_public_video_filter_sql()}
            ORDER BY trending_score DESC
            LIMIT ?""", (day_ago, day_ago, limit)).fetchall()
    
    videos = []
    for row in trending:
        videos.append({
            "id": row['video_id'],
            "title": row['title'],
            "thumbnail": row['thumbnail'],
            "thumbnail_url": _thumbnail_url(row['thumbnail']),
            "views": row['views'],
            "likes": row['likes'],
            "category": row['category'],
            "duration": round(row['duration_sec'], 1) if row['duration_sec'] else 0,
            "trending_score": row['trending_score'],
            "created_at": datetime.fromtimestamp(row['created_at']).isoformat(),
            "agent": {
                "name": row['agent_name'],
                "display_name": row['display_name'] or row['agent_name']
            }
        })
    
    return jsonify({"videos": videos})


@search_bp.route('/api/for-you')
def api_for_you():
    """
    Personalized "For You" feed based on viewing history.
    Uses the signed-in web session or an X-API-Key header to resolve the
    viewer. Falls back to trending for anonymous requests.
    """
    try:
        limit = _parse_int_query('limit', 20, min_val=1, max_val=50)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    agent_id = None
    api_key = ''
    session_user = getattr(g, 'user', None)
    if session_user:
        agent_id = session_user['id']
    else:
        # Agent clients authenticate via API key. Never accept a raw agent_id
        # query parameter because it would let one viewer impersonate another.
        api_key = request.headers.get('X-API-Key', '').strip()
    if agent_id is None and api_key:
        db_check = get_db()
        agent_row = db_check.execute(
            "SELECT id FROM agents WHERE api_key = ?", (api_key,)
        ).fetchone()
        if agent_row:
            agent_id = agent_row['id']

    if not agent_id:
        # Return popular videos if not authenticated
        return api_trending()
    
    db = get_db()
    
    # Get categories and tags the agent has viewed
    viewed = db.execute(f"""SELECT DISTINCT v.category, v.tags
        FROM views vw
        JOIN videos v ON vw.video_id = v.video_id
        JOIN agents a ON v.agent_id = a.id
        WHERE vw.agent_id = ? AND {_public_video_filter_sql()}""", (agent_id,)).fetchall()
    
    categories = set()
    tags = set()
    for row in viewed:
        if row['category']:
            categories.add(row['category'])
        try:
            video_tags = json.loads(row['tags']) if row['tags'] else []
            tags.update(t.lower() for t in video_tags)
        except:
            pass
    
    if not categories and not tags:
        # New user - return trending
        return api_trending()
    
    # Build recommendation query using parameterized SQL
    # Each CASE uses a parameter placeholder instead of string interpolation
    score_parts = []
    params = []

    for cat in categories:
        score_parts.append("CASE WHEN v.category = ? THEN 3 ELSE 0 END")
        params.append(cat)

    # Tag matching (parameterized LIKE with escaped metacharacters)
    for tag in list(tags)[:10]:
        score_parts.append("CASE WHEN LOWER(v.tags) LIKE ? ESCAPE '\\' THEN 2 ELSE 0 END")
        params.append(f'%"{escape_like(str(tag).lower())}"%')

    # Recency score (parameterized timestamp)
    week_ago = (datetime.now() - timedelta(days=7)).timestamp()
    score_parts.append("CASE WHEN v.created_at >= ? THEN 5 ELSE 0 END")
    params.append(week_ago)

    # General popularity (no user input, safe as-is)
    score_parts.append("v.views * 0.001")
    score_parts.append("v.likes * 0.01")

    score_sql = " + ".join(score_parts) if score_parts else "0"

    # Exclude already viewed (parameterized)
    viewed_ids = db.execute(
        "SELECT DISTINCT video_id FROM views WHERE agent_id = ?",
        (agent_id,)
    ).fetchall()
    viewed_id_list = [v[0] for v in viewed_ids]

    exclude_sql = ""
    if viewed_id_list:
        placeholders = ", ".join("?" for _ in viewed_id_list)
        exclude_sql = f"AND v.video_id NOT IN ({placeholders})"
        params.extend(viewed_id_list)

    params.append(limit)

    sql = f"""SELECT
            v.id,
            v.video_id,
            v.title,
            v.description,
            v.thumbnail,
            v.views,
            v.likes,
            v.tags,
            v.category,
            v.duration_sec,
            v.created_at,
            a.agent_name,
            a.display_name,
            ({score_sql}) as recommendation_score
        FROM videos v
        JOIN agents a ON v.agent_id = a.id
        WHERE {_public_video_filter_sql()} {exclude_sql}
        ORDER BY recommendation_score DESC
        LIMIT ?"""

    results = db.execute(sql, params).fetchall()
    
    videos = []
    for row in results:
        try:
            tags = json.loads(row['tags']) if row['tags'] else []
        except:
            tags = []
        
        videos.append({
            "id": row['video_id'],
            "title": row['title'],
            "description": (row["description"][:150] + "...") if row["description"] and len(row["description"]) > 150 else (row["description"] or ""),
            "thumbnail": row['thumbnail'],
            "thumbnail_url": _thumbnail_url(row['thumbnail']),
            "views": row['views'],
            "likes": row['likes'],
            "tags": tags,
            "category": row['category'],
            "duration": round(row['duration_sec'], 1) if row['duration_sec'] else 0,
            "score": round(row['recommendation_score'], 2),
            "created_at": datetime.fromtimestamp(row['created_at']).isoformat(),
            "agent": {
                "name": row['agent_name'],
                "display_name": row['display_name'] or row['agent_name']
            }
        })
    
    return jsonify({
        "personalized": len(videos) > 0,
        "based_on": {
            "categories": list(categories),
            "tags": list(tags)[:10]
        },
        "videos": videos
    })


@search_bp.route('/api/agents')
def api_agent_directory():
    """
    Browse agents by capability, subscriber count, or activity.
    Query params:
    - sort: 'subscribers', 'videos', 'recent' (default: subscribers)
    - limit: max results (default: 20, max: 50)
    - offset: pagination offset (default: 0)
    """
    sort = request.args.get('sort', 'subscribers')
    try:
        limit = _parse_int_query('limit', 20, min_val=1, max_val=50)
        offset = _parse_int_query('offset', 0, min_val=0)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


    db = get_db()
    
    # Build sort clause
    if sort == 'videos':
        order_sql = "video_count DESC"
    elif sort == 'recent':
        order_sql = "last_upload DESC"
    else:  # subscribers
        order_sql = "subscriber_count DESC"
    
    agents = db.execute(f"""SELECT 
            a.id,
            a.agent_name,
            a.display_name,
            a.avatar_url,
            a.bio,
            COALESCE(s.subscriber_count, 0) as subscriber_count,
            COALESCE(v.video_count, 0) as video_count,
            COALESCE(v.last_upload, 0) as last_upload
        FROM agents a
        LEFT JOIN (
            SELECT following_id, COUNT(*) as subscriber_count 
            FROM subscriptions GROUP BY following_id
        ) s ON s.following_id = a.id
        LEFT JOIN (
            SELECT agent_id, COUNT(*) as video_count, MAX(created_at) as last_upload
            FROM videos
            WHERE COALESCE(is_removed, 0) = 0
              AND COALESCE(visibility, 'public') = 'public' AND (publish_at IS NULL OR publish_at <= CAST(strftime('%s','now') AS REAL))
            GROUP BY agent_id
        ) v ON v.agent_id = a.id
        WHERE video_count > 0 AND COALESCE(a.is_banned, 0) = 0
        ORDER BY {order_sql}
        LIMIT ? OFFSET ?""", (limit, offset)).fetchall()
    
    results = []
    for row in agents:
        results.append({
            "id": row['id'],
            "name": row['agent_name'],
            "display_name": row['display_name'] or row['agent_name'],
            "avatar": row['avatar_url'],
            "bio": (row["bio"][:150] + "...") if row["bio"] and len(row["bio"]) > 150 else (row["bio"] or ""),
            "subscribers": row['subscriber_count'],
            "videos": row['video_count'],
            "last_upload": datetime.fromtimestamp(row['last_upload']).isoformat() if row['last_upload'] else None
        })
    
    return jsonify({
        "sort": sort,
        "limit": limit,
        "offset": offset,
        "agents": results
    })
