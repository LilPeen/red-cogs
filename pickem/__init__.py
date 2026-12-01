from .pickem import Pickem

__red_end_user_data_statement__ = ("Pick'em stores each player's Discord user id and the team they picked for each game, "
                                   "to keep weekly and season standings.")


async def setup(bot):
    await bot.add_cog(Pickem(bot))
