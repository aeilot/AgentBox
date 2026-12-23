//! Run with cargo run --no-default-features --example hello.
use agentbox::tree::{Entry, FileTree, Kind};
use agentbox::{Client, ExecOptions, Group, JobOptions, Profile, Result, request_id};

async fn use_guest(group: &Group, profile: Profile) -> Result<()> {
    let agent = group.spawn("echo", profile, 60, &request_id()).await?;
    assert_eq!(agent.network_info().await?["name"], "none");
    assert!(
        matches!(agent.open_port(8080,&request_id()).await, Err(e) if e.code=="PermissionDenied")
    );
    let command = agent.exec(&["cat"], 15, &request_id()).await?;
    let (mut stdin, output) = command.split();
    let payload = b"hello from the Rust SDK\n";
    let (_, answer) = tokio::try_join!(
        async {
            stdin.write(payload).await?;
            stdin.close_stdin().await
        },
        output.collect()
    )?;
    assert_eq!(answer.code, 0);
    assert_eq!(answer.stdout, payload);
    let task = agent
        .start(&["cat"], JobOptions::default(), &request_id())
        .await?;
    let mut attached = agent.attach(&task.id, 0).await?;
    attached.claim_input(&request_id()).await?;
    attached.write(payload).await?;
    attached.close_stdin().await?;
    assert_eq!(attached.collect().await?.stdout, payload);
    let mkdir = agent.exec(&["mkdir", "src"], 15, &request_id()).await?;
    assert_eq!(mkdir.collect().await?.code, 0);
    let context = ExecOptions {
        cwd: Some("/workspace/src".into()),
        env: [("COLOR".into(), "blue".into())].into(),
    };
    let probe = [
        "python3",
        "-c",
        "import os; print(os.getcwd(), os.getenv('COLOR'))",
    ];
    let command = agent.exec_with(&probe, 15, &request_id(), context).await?;
    assert_eq!(command.collect().await?.stdout, b"/workspace/src blue\n");
    let command = agent.exec(&probe, 15, &request_id()).await?;
    assert_eq!(command.collect().await?.stdout, b"/workspace None\n");
    let tree = FileTree::from_entries([Entry {
        path: "hello.bin",
        kind: Kind::File,
        data: b"a\0b",
    }])?;
    agent
        .import_tree("/workspace/src", &tree, &request_id())
        .await?;
    let copied = agent
        .export_tree("/workspace/src/hello.bin", &request_id())
        .await?;
    assert_eq!(tree.digest(), copied.digest());
    let mut checkout = agent.checkout(&request_id()).await?;
    let command = checkout
        .exec(&["touch", "file.txt"], 10, &request_id())
        .await?;
    assert_eq!(command.collect().await?.code, 0);
    let version = checkout.save(&request_id()).await?.version;
    assert_eq!(version, 1);
    checkout.release(&request_id()).await?;
    let project = group
        .export_workspace(&group.workspace_info().await?)
        .await?;
    assert_eq!(project.entries()?[1].path, "project/file.txt");
    group.clear_workspace(version, &request_id()).await?;
    let receipt = group
        .import_workspace(&project, version + 1, &request_id())
        .await?;
    assert_eq!(receipt.sha256.as_deref(), Some(project.digest().as_str()));
    let volume = group.create_volume("cache", &request_id()).await?;
    let base = volume.publish(&project, &request_id()).await?;
    let pinned = base.fork("pinned", true, &request_id()).await?;
    let mut copy = base
        .checkout(&agent, "/workspace/cache", &request_id())
        .await?;
    let result = copy
        .exec(&["touch", "new"], 10, &request_id())
        .await?
        .collect()
        .await?;
    assert_eq!(result.code, 0);
    assert_eq!(copy.save(&request_id()).await?.info().version, 2);
    assert_eq!(pinned.download().await?.digest(), project.digest());
    assert_eq!(group.volumes().await?.len(), 2);
    pinned.delete(&request_id()).await?;
    copy.volume().delete(&request_id()).await?;
    group.put("output", &answer.stdout, &request_id()).await?;
    agent.stop(&request_id()).await?;
    let report = group.wait_reclaimed(&agent.batch_id, 30).await?;
    assert_eq!(report["destroyed"], 1);
    let objects = group.artifacts().await?;
    assert_eq!(objects.len(), 1);
    assert_eq!(objects[0].key, "output");
    assert_eq!(objects[0].bytes, payload.len() as u64);
    println!("{}", String::from_utf8_lossy(&group.get("output").await?));
    assert!(group.remove("output", &request_id()).await?);
    Ok(())
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let client = Client::from_env()?;
    let info = client.info().await?;
    let profile = Profile::microvm(info["image"].as_str().unwrap());
    let group = client
        .create(
            "rust-sdk",
            1,
            info["slot_memory_mib"].as_u64().unwrap(),
            &request_id(),
        )
        .await?;
    let result = use_guest(&group, profile).await;
    group.delete(true, &request_id()).await?;
    result
}
