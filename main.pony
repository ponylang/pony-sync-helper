use "cli"
use ct = "constrained_types"
use "net"
use req = "github_rest_api/request"

actor Main
  new create(env: Env) =>
    let cs =
      try
        CommandSpec.leaf(
          "pony_sync_helper",
          "Gather recently modified issues from repos or " +
            "all repos in a project (defaults to last 7 days)",
          [
            OptionSpec.string(
              "github_token",
              "GitHub personal access token"
              where short' = 't', default' = "")?
            OptionSpec.bool(
              "show_archived", "Show archived repos"
              where short' = 'a', default' = false)?
            OptionSpec.bool(
              "show_empty",
              "Show repos with no issues or PRs"
              where short' = 'e', default' = false)?
            OptionSpec.string(
              "org", "Target org" where short' = 'o')?
            OptionSpec.string(
              "label", "Label to search on"
              where short' = 'l')?
          ]
        )? .> add_help()?
      else
        env.exitcode(-1)
        return
      end

    let cmd =
      match \exhaustive\ CommandParser(cs).parse(env.args, env.vars)
      | let c: Command =>
        c
      | let ch: CommandHelp =>
        ch.print_help(env.out)
        return
      | let se: SyntaxError =>
        env.err.print(se.string())
        env.exitcode(1)
        return
      end

    let token = cmd.option("github_token").string()
    let org = cmd.option("org").string()
    let show_archived = cmd.option("show_archived").bool()
    let show_empty = cmd.option("show_empty").bool()
    let label = cmd.option("label").string()

    let github_token =
      if token == "" then
        None
      else
        match \exhaustive\ req.MakeGitHubToken(token)
        | let t: req.GitHubToken => t
        | let failure: ct.ValidationFailure =>
          env.err.print(
            "Invalid GitHub token from --github_token or " +
              "PONY_SYNC_HELPER_GITHUB_TOKEN:")
          for e in failure.errors().values() do
            env.err.print(e)
          end
          env.exitcode(1)
          return
        end
      end

    let creds = req.Credentials(TCPConnectAuth(env.root), github_token)

    let helper =
      SyncHelper(
        creds,
        org,
        label,
        show_archived,
        show_empty,
        env.out,
        env.err,
        {(code: I32) => env.exitcode(code) } val)
    helper.start()
