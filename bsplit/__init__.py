from .bsplit import BSplit

__red_end_user_data_statement__ = ("B-split stores bills people split (items, who claimed what, who paid) and the pay info "
                                   "people choose to save. `!bsplit pay` changes it; data deletion requests remove pay info.")


async def setup(bot):
    await bot.add_cog(BSplit(bot))
