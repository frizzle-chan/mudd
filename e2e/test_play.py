"""Players join, look, take, open, drop, walk, pay, trade and bet."""

from __future__ import annotations

import re

from PIL import ImageSequence

from conftest import REPO, STARTING_BALANCE, World
from fake_discord import Obj
from images import difference, load

# The bot's own regression baselines allow 0.1 % as well.
SAME = 0.001


def money(text: str) -> int:
    """The last amount in a text, such as the new balance in a receipt."""
    return int(re.findall(r"¤([\d,]+)", text)[-1].replace(",", ""))


def test_ping_shows_the_commit(world: World, expected_commit: str) -> None:
    player = world.join("pinger")
    reply = world.discord.send_slash_command(
        "ping", user=player, channel=world.room("foyer")
    )
    assert reply.content.startswith("Pong!")
    assert reply.content.endswith(f"/commit/{expected_commit}")


def test_a_newcomer_sees_only_the_foyer_and_looks_around(world: World) -> None:
    player = world.join("newcomer")
    foyer = world.room("foyer")
    assert world.rooms_seen_by(player) == {"foyer"}
    assert world.location(player) == "foyer"
    assert world.balance(player) == STARTING_BALANCE

    def look(at: str) -> str:
        reply = world.discord.send_slash_command(
            "look", {"at": at}, user=player, channel=foyer
        )
        assert reply.ephemeral
        return reply.content

    offered = world.discord.autocomplete("look", "at", user=player, channel=foyer)
    names = {choice["name"]: choice["value"] for choice in offered}
    assert offered[0]["name"].endswith("Foyer")
    assert {"Wooden Table", "Inscribed Plaque"} <= set(names)
    assert "grand entryway" in look(offered[0]["value"])
    # Typed by hand, inherited from two prototypes, rendered by Jinja.
    assert "sturdy oak table with worn edges" in look("wooden table")
    typed = world.discord.autocomplete("look", "at", "plaq", user=player, channel=foyer)
    assert [choice["name"] for choice in typed] == ["Inscribed Plaque"]
    assert "Welcome to my mansion!" in look(typed[0]["value"])
    assert look("xylophone") == "You don't see that here."
    reply = world.interact(player, "Wooden Table", "qqqqqq")
    assert reply.content == "You can't do that."


def test_take_an_item_use_it_in_the_inventory_and_drop_it(world: World) -> None:
    player, witness = world.join("taker"), world.join("witness")
    foyer = world.room("foyer")
    world.wait_for_thing(witness, "Handwritten Note")

    taken = world.interact(player, "Handwritten Note", "take")
    assert taken.ephemeral
    assert "tuck it into your pocket" in taken.content
    world.discord.wait_for_message(foyer, "pockets **Handwritten Note")
    world.discord.wait_until(
        lambda: any("Note" in name for name in world.inventory(player)),
        what="the note's inventory thread",
    )
    assert not any("Note" in thing for thing in world.things(witness))
    owned = world.things(player, "i.")
    assert {name.split()[0] for name in owned} == {"Wallet", "Map", "Handwritten"}

    # In the item's own thread the item is the only thing on offer.
    [thread] = [t for name, t in world.inventory(player).items() if "Note" in name]
    assert "crumpled piece of paper" in world.discord.messages(thread)[0]["content"]
    opened = world.interact(player, "Note", "open", channel=thread)
    assert "You unfold the" in opened.content
    again = world.interact(player, "Note", "take", channel=thread)
    assert again.content == "You already have that."

    dropped = world.interact(player, "Note", "drop", channel=thread)
    assert "You've successfully experimented" in dropped.content
    world.discord.wait_until(
        lambda: not any("Note" in name for name in world.inventory(player)),
        what="the note's inventory thread to go away",
    )
    assert any("Note" in thing for thing in world.things(witness))


def test_open_a_container_and_close_it(world: World) -> None:
    player = world.join("opener")
    world.walk(player, "gallery", "library")
    closed = set(world.things(player))
    assert not any("WLFGRL" in thing for thing in closed)

    opened = world.interact(player, "Wooden Chest", "open")
    assert "Machine Girl - WLFGRL" in opened.content
    inside = set(world.things(player))
    assert any(name.startswith("[Close Wooden Chest]") for name in inside)
    assert "Machine Girl - WLFGRL" in inside
    assert "Long Couches" not in inside, "only the open container is in focus"
    world.interact(player, "Machine Girl - WLFGRL", "play")
    world.discord.wait_for_message(world.room("library"), "on the record player")

    assert "You close the" in world.interact(player, "Wooden Chest", "close").content
    assert set(world.things(player)) == closed


def test_walking_moves_the_permissions(world: World) -> None:
    player, bystander = world.join("walker"), world.join("bystander")
    foyer = world.room("foyer")
    offered = world.discord.autocomplete(
        "move", "destination", user=player, channel=foyer
    )
    exits = {choice["value"] for choice in offered}
    assert exits == {"sitting-room", "gallery", "hallway"}

    lost = world.discord.send_slash_command(
        "move", {"destination": "kitchen"}, user=player, channel=foyer
    )
    assert "You can't go there" in lost.content
    assert world.rooms_seen_by(player) == {"foyer"}

    world.walk(player, "hallway")
    assert world.location(player) == "hallway"
    assert world.rooms_seen_by(bystander) == {"foyer"}
    world.discord.wait_for_message(foyer, "** moved to hallway")
    arrival = f"<@{player['id']}> entered"
    world.discord.wait_for_message(world.room("hallway"), arrival)
    world.walk(player, "foyer")


def test_pay_another_player(world: World) -> None:
    payer, payee = world.join("payer"), world.join("payee")
    absent = world.join("absentee")
    world.walk(absent, "hallway")
    foyer = world.room("foyer")

    def pay(amount: int, to: Obj = payee) -> str:
        reply = world.discord.send_slash_command(
            "pay", {"to": to["id"], "amount": amount}, user=payer, channel=foyer
        )
        return reply.content

    offered = world.discord.autocomplete("pay", "to", "paye", user=payer, channel=foyer)
    assert payee["id"] in [choice["value"] for choice in offered]
    receipt = pay(250)
    assert receipt.startswith("You paid ¤250 to")
    assert money(receipt) == world.balance(payer) == STARTING_BALANCE - 250
    assert world.balance(payee) == STARTING_BALANCE + 250
    wallet = world.inventory(payer)["Wallet"]
    world.discord.wait_for_message(wallet, "250")

    assert pay(10**6) == "You don't have enough money."
    assert pay(-5) == "Amount must be positive."
    assert "is not in the same room" in pay(1, to=absent)
    assert world.balance(payer) == STARTING_BALANCE - 250
    unbalanced = world.sql(
        "SELECT count(*) FROM (SELECT FROM currency_ledger"
        " GROUP BY transaction_id HAVING sum(amount) <> 0) t"
    )
    assert unbalanced == "0", "the double-entry ledger does not add up"


def test_sell_to_a_shop_and_buy_it_back(world: World) -> None:
    player = world.join("trader")
    world.wait_for_thing(player, "Flower Vase")
    world.interact(player, "Flower Vase", "take")
    world.walk(player, "hallway", "banquet-hall")
    hall = world.room("banquet-hall")
    alone = world.discord.send_slash_command(
        "sell", {"item": "anything"}, user=player, channel=hall
    )
    assert "You're not trading with a merchant" in alone.content

    world.interact(player, "Shopkeeper", "talk")
    world.discord.wait_until(lambda: world.discord.threads(hall), what="the shop")
    [thread] = world.discord.threads(hall)
    overview = world.discord.wait_for_message(thread, "# General Store")
    assert "The shelves are empty." in overview["content"]

    def offers(verb: str) -> list[Obj]:
        return world.discord.autocomplete(
            verb, "item", "vase", user=player, channel=thread
        )

    def trade(verb: str) -> tuple[int, int]:
        """Trade the vase; returns the price and the balance on the receipt."""
        # The bot stores the session only after it has posted the overview.
        world.discord.wait_until(lambda: offers(verb), what=f"/{verb} to offer it")
        [choice] = offers(verb)
        reply = world.discord.send_slash_command(
            verb, {"item": choice["value"]}, user=player, channel=thread
        )
        assert "Flower Vase" in reply.content, reply
        return money(choice["name"]), money(reply.content)

    price, balance = trade("sell")
    assert price > 0
    assert balance == world.balance(player) == STARTING_BALANCE + price
    world.discord.wait_until(
        lambda: "Flower Vase" in world.discord.messages(thread)[0]["content"],
        what="the vase on the shelves",
    )
    cost, balance = trade("buy")
    assert cost > price
    assert balance == world.balance(player) == STARTING_BALANCE + price - cost
    world.discord.wait_until(
        lambda: any("Flower Vase" in name for name in world.inventory(player)),
        what="the vase in the inventory",
    )


def test_map_is_drawn_with_its_layers_and_font(world: World) -> None:
    player = world.join("mapper")
    baselines = REPO / "mudd" / "map" / "rendering_image_test"
    nowhere = load(baselines / "test_no_rooms_visited.png")
    foyer_only = load(baselines / "test_single_room_visited.png")
    reply = world.discord.send_slash_command(
        "map", user=player, channel=world.room("foyer")
    )
    assert reply.ephemeral
    assert reply.message is not None
    [attachment] = reply.message["attachments"]
    drawn = load(world.discord.attachment_bytes(attachment))
    assert difference(drawn, foyer_only) <= SAME
    assert difference(drawn, nowhere) > SAME, "the discovered room is missing"
    # The title alone: it is too small a part of the map to show up above.
    title = (0, 0, drawn.width, 44)
    assert difference(drawn, foyer_only, title) <= SAME, "not drawn with UnifontEX"

    # A room without its picture is left out silently, so look at all of them.
    world.sql(
        "INSERT INTO room_visits (user_id, room_id)"
        f" SELECT {player['id']}, id FROM rooms ON CONFLICT DO NOTHING"
    )
    reply = world.discord.send_slash_command(
        "map", user=player, channel=world.room("foyer")
    )
    assert reply.message is not None
    [attachment] = reply.message["attachments"]
    drawn = load(world.discord.attachment_bytes(attachment))
    everything = load(baselines / "test_all_rooms_visited.png")
    assert difference(drawn, everything) <= SAME, "rooms are missing on the map"


def test_a_race_from_announcement_to_payout(world: World) -> None:
    horse_role = world.discord.add_role(world.guild, "horse")
    player = world.join("punter", horse_role)
    foyer, track = world.room("foyer"), world.room("race-track")
    world.walk(player, "gallery", "courtyard", "race-track")

    # Drawing the race occupies the bot for some seconds; do nothing meanwhile.
    world.discord.send_message(player, track, "!horse")
    announcement = world.discord.wait_for_message(track, "# Race #1", timeout=120)
    [attachment] = announcement["attachments"]
    drawn = load(world.discord.attachment_bytes(attachment))
    baseline = load(
        REPO / "mudd/racing/race_image_test/test_announcement.png"
    )  # also race 1, with other horses: the title and column heads are the same
    heading = (0, 0, drawn.width, 69)
    assert difference(drawn, baseline, heading) <= SAME, "not drawn with UnifontEX"
    thread = world.discord.channel(world.guild, "Race #1")

    def bet(horse: str, amount: int, channel: Obj = track) -> str:
        reply = world.discord.send_slash_command(
            "bet", {"horse": horse, "amount": amount}, user=player, channel=channel
        )
        return reply.content

    offered = world.discord.autocomplete("bet", "horse", user=player, channel=track)
    horses = [choice["value"] for choice in offered]
    assert len(horses) == 10
    assert bet(horses[0], 1) == "Minimum bet is ¤5."
    assert bet(horses[0], 10**6) == "You don't have enough money."
    assert money(bet(horses[0], 10)) == STARTING_BALANCE - 10
    assert money(bet(horses[0], 0)) == STARTING_BALANCE, "a cancelled bet is refunded"
    for horse in horses:  # one of them has to win
        assert "Bet ¤10 on" in bet(horse, 10, thread)
    staked = 10 * len(horses)
    assert world.balance(player) == STARTING_BALANCE - staked

    # A race takes five minutes, so let the database believe that they passed.
    world.sql("UPDATE race_messages SET post_at = post_at - interval '1 hour'")
    world.discord.wait_until(
        lambda: world.sql("SELECT status FROM races") == "finished",
        timeout=90,
        what="the race to finish",
    )
    finish = world.discord.wait_for_message(thread, " wins!")
    posted = {
        a["filename"]: world.discord.attachment_bytes(a)
        for message in world.discord.messages(thread)
        for a in message["attachments"]
    }
    animations = [data for name, data in posted.items() if name.endswith(".gif")]
    assert len(animations) == 12
    for data in animations:
        frames = list(ImageSequence.Iterator(load(data, "GIF")))
        assert len(frames) == 6
    for name in ("starting_gate.png", "photo_finish.png", "winner.png"):
        assert load(posted[name]).width > 300
    [poll] = [m["poll"] for m in world.discord.messages(thread) if m.get("poll")]
    assert len(poll["answers"]) == 10
    assert poll["results"]["is_finalized"]

    results = world.discord.wait_for_message(thread, "### Betting Results")
    [(winner, payout)] = [
        (row["name"], row["payout"])
        for row in world.rows(
            "SELECT h.name, b.payout FROM bets b JOIN horses h ON h.id = b.horse_id"
            " WHERE b.payout > 0"
        )
    ]
    assert f"## {winner} wins!" in finish["content"]
    assert f"on **{winner}** and won **¤{payout:,}**" in results["content"]
    assert payout > 10
    assert world.balance(player) == STARTING_BALANCE - staked + payout
    world.discord.wait_idle(1)

    world.walk(player, "courtyard", "gallery", "foyer")
    assert "at the race track!" in bet(horses[0], 10, foyer)
