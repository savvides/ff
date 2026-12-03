from __future__ import annotations

TOOL_SCHEMAS = [
    {
        "name": "get_weekly_waivers",
        "description": "Rank unrostered players by current-week whole-lineup improvement for one team.",
        "parameters": {"type": "object", "properties": {
            "team": {"type": "string"}, "position": {"type": "string"},
            "limit": {"type": "integer"}, "trending_only": {"type": "boolean"}
        }}
    },
    {
        "name": "get_player_comparison",
        "description": "Compare exactly two rostered players for current-week start/sit.",
        "parameters": {"type": "object", "properties": {
            "team": {"type": "string"},
            "player_ids": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 2}
        }, "required": ["player_ids"]}
    },
    {
        "name": "setup_league",
        "description": "Onboard or set up Sleeper league by username.",
        "parameters": {
            "type": "object",
            "properties": {
                "username": {"type": "string", "description": "Sleeper username"}
            },
            "required": ["username"]
        }
    },
    {
        "name": "evaluate_trade",
        "description": "Evaluate trade fairness and window/duration/RB/seasonal strategy filters between given assets and received assets.",
        "parameters": {
            "type": "object",
            "properties": {
                "give": {"type": "array", "items": {"type": "string"}, "description": "Assets to give up"},
                "get": {"type": "array", "items": {"type": "string"}, "description": "Assets to receive"}
            },
            "required": ["give", "get"]
        }
    },
    {
        "name": "get_lineup",
        "description": "Get optimal starting lineup for a single team and NFL week.",
        "parameters": {
            "type": "object",
            "properties": {
                "team": {"type": "string", "description": "Team name or roster owner"},
                "week": {"type": "integer", "description": "NFL week number"}
            }
        }
    },
    {
        "name": "get_waivers",
        "description": "Get top waiver targets ranked by dynasty value.",
        "parameters": {
            "type": "object",
            "properties": {
                "position": {"type": "string", "description": "Positional filter (QB, RB, WR, TE)"},
                "limit": {"type": "integer", "description": "Number of targets to return"},
                "free_agents_only": {"type": "boolean", "description": "Filter for unrostered players only"}
            }
        }
    },
    {
        "name": "get_roster",
        "description": "Get roster breakdown and dynasty valuation.",
        "parameters": {
            "type": "object",
            "properties": {
                "team": {"type": "string", "description": "Team name or roster owner"}
            }
        }
    },
    {
        "name": "get_power_rankings",
        "description": "Get power rankings for all teams in the league.",
        "parameters": {
            "type": "object",
            "properties": {}
        }
    },
    {
        "name": "get_picks",
        "description": "Get future draft picks owned by a team or all teams.",
        "parameters": {
            "type": "object",
            "properties": {
                "team": {"type": "string", "description": "Team name or roster owner"}
            }
        }
    },
    {
        "name": "get_roster_cleanup",
        "description": "Audit roster for drops and taxi moves.",
        "parameters": {
            "type": "object",
            "properties": {
                "team": {"type": "string", "description": "Team name or roster owner"}
            }
        }
    },
    {
        "name": "get_movers",
        "description": "Get buy-low or sell-high candidates based on dynasty vs redraft gap.",
        "parameters": {
            "type": "object",
            "properties": {
                "buy": {"type": "boolean", "description": "True for buy-low candidates, False for sell-high candidates"},
                "limit": {"type": "integer", "description": "Number of players to return"}
            }
        }
    },
    {
        "name": "get_draft_fit",
        "description": "Get draft fit rankings tailored to team competitive status.",
        "parameters": {
            "type": "object",
            "properties": {
                "team": {"type": "string", "description": "Team name or roster owner"},
                "position": {"type": "string", "description": "Positional filter (QB, RB, WR, TE)"},
                "limit": {"type": "integer", "description": "Number of fit candidates to return"},
                "mode": {
                    "type": "string",
                    "enum": ["auto", "contend", "rebuild"],
                    "description": "Optional status override (auto uses live window diagnosis, ignoring saved config)"
                }
            }
        }
    },
    {
        "name": "get_standings",
        "description": "Simulated rest of season for every team: expected wins, playoff odds, projected rookie-draft slot.",
        "parameters": {"type": "object", "properties": {}}
    },
    {
        "name": "get_trade_plan",
        "description": "A team's trade stance (seller, buyer or hold) with the players to shop and to target, each with a reason.",
        "parameters": {"type": "object", "properties": {
            "team": {"type": "string", "description": "Team name or roster owner"}
        }}
    },
    {
        "name": "get_dynasty_values",
        "description": "Get top overall player dynasty values.",
        "parameters": {
            "type": "object",
            "properties": {
                "position": {"type": "string", "description": "Positional filter (QB, RB, WR, TE)"},
                "limit": {"type": "integer", "description": "Number of players to return"}
            }
        }
    },
    {
        "name": "get_team_window",
        "description": (
            "Diagnose a team's competitive window (contend, middle trap with pivot lean, or rebuild) "
            "using starters, Max PF, future pick capital, RB option exposure, and seasonal liquidity timing."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "team": {"type": "string", "description": "Team name or roster owner"},
                "mode": {
                    "type": "string",
                    "enum": ["auto", "contend", "rebuild"],
                    "description": "Optional target window override"
                }
            }
        }
    },
    {
        "name": "get_player_news",
        "description": "Get merged multi-source news, deterministic flags, and feed health for one player.",
        "parameters": {
            "type": "object",
            "properties": {
                "player": {"type": "string", "description": "Player name or Sleeper ID"}
            },
            "required": ["player"]
        }
    },
    {
        "name": "draft_class_board",
        "description": (
            "Get the ranked upcoming rookie draft class board for this league's scoring/format, "
            "including tiers, projected pick ranges, watchlist tags, and recent stock movement."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "year": {"type": "integer", "description": "Draft class year (defaults to next rookie season)."},
                "position": {"type": "string", "description": "Optional positional filter (QB, RB, WR, TE)."},
                "limit": {"type": "integer", "description": "Number of prospects to return (default 25)."},
                "source": {
                    "type": "string",
                    "enum": ["auto", "espn", "market", "import"],
                    "description": "Board source override (default auto).",
                },
                "targets_only": {"type": "boolean", "description": "If true, return only watchlist targets."},
            },
        },
    },
    {
        "name": "draft_class_pick",
        "description": (
            "Inspect simulated rookie draft slot range, playoff-bubble split, and prospect availability odds "
            "for a draft slot ('1.06'), pick tier ('2027 1st mid'), or team/manager ('Troy Harris')."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Pick slot ('1.06'), tier ('2027 1st mid'), or team/manager ('Troy Harris').",
                },
                "year": {"type": "integer", "description": "Draft class year (defaults to next rookie season)."},
                "source": {
                    "type": "string",
                    "enum": ["auto", "espn", "market", "import"],
                    "description": "Board source override (default auto).",
                },
                "sims": {"type": "integer", "description": "Monte Carlo simulation trials (default 500)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "draft_class_strategy",
        "description": (
            "Combine a team's competitive window, positional holes, owned upcoming rookie picks, "
            "watchlist reachability and trade-up slots, and nearby positional tier cliffs."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "team": {"type": "string", "description": "Team name or roster owner (defaults to your team)."},
                "year": {"type": "integer", "description": "Draft class year (defaults to next rookie season)."},
                "source": {
                    "type": "string",
                    "enum": ["auto", "espn", "market", "import"],
                    "description": "Board source override (default auto).",
                },
                "sims": {"type": "integer", "description": "Monte Carlo simulation trials (default 500)."},
            },
        },
    },
    {
        "name": "review_trade",
        "description": (
            "Run all 7 deterministic red-team checks on a proposed trade "
            "(asset resolution, net value consensus, offer realism, window filters, "
            "roster-spot tax, pick sensitivity, and news/injury risk) and return a DecisionReview."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "give": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Assets you give up (player names or picks)",
                },
                "get": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Assets you receive (player names or picks)",
                },
                "partner": {
                    "type": "string",
                    "description": "Optional trade partner team name or username for pick attribution and window fit",
                },
                "market": {
                    "type": "string",
                    "enum": ["dp", "ktc", "fc", "both"],
                    "description": "Secondary market to evaluate alongside FantasyCalc (default: dp)",
                },
                "fc_only": {
                    "type": "boolean",
                    "description": "If true, evaluate using FantasyCalc only and skip secondary market checks",
                },
                "mode": {
                    "type": "string",
                    "enum": ["auto", "contend", "rebuild"],
                    "description": "Optional window target override (auto, contend, or rebuild)",
                },
            },
            "required": ["give", "get"],
        },
    },
    {
        "name": "review_waiver",
        "description": (
            "Run all 6 deterministic red-team checks on a proposed waiver claim "
            "(eligibility, free IR/taxi slot check, drop opportunity cost, window fit, "
            "FAAB calibration, and news/injury risk) and return a DecisionReview."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "add": {
                    "type": "string",
                    "description": "Player name or Sleeper ID to add",
                },
                "drop": {
                    "type": "string",
                    "description": "Optional player name or Sleeper ID to drop",
                },
                "bid": {
                    "type": "integer",
                    "description": "Optional proposed FAAB bid in dollars",
                },
                "team": {
                    "type": "string",
                    "description": "Team name or roster owner (defaults to your team)",
                },
                "mode": {
                    "type": "string",
                    "enum": ["auto", "contend", "rebuild"],
                    "description": "Optional window target override (auto, contend, or rebuild)",
                },
            },
            "required": ["add"],
        },
    },
    {
        "name": "review_lineup",
        "description": (
            "Run all 6 deterministic red-team checks on a weekly starting lineup "
            "(starter legality, points left on bench, toss-up margins, kickoff flex trap, "
            "immediate waiver upgrades, and news/window context) and return a DecisionReview."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "team": {
                    "type": "string",
                    "description": "Team name or roster owner (defaults to your team)",
                },
                "week": {
                    "type": "integer",
                    "description": "NFL week number (defaults to the current/upcoming week)",
                },
                "season": {
                    "type": "string",
                    "description": "Season year (defaults to your league season)",
                },
            },
        },
    },
]

ALLOWED_TOOLS: list[str] = [str(t["name"]) for t in TOOL_SCHEMAS]
